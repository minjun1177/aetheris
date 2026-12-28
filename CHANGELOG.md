# Changelog

What changed, and why it was worth changing. Versions follow [semantic
versioning](https://semver.org), and from 1.0.0 the surface named in
[Compatibility](#compatibility) is a promise rather than a record: it moves on a
major version and nowhere else. It was written down and pinned by a test from
0.6.0 onwards for exactly that reason - the promise is one this project had
already been keeping for several releases before it was made.

Releases before 1.0.0 were published as **simple-harness**, and the entries
below say so where they said so at the time. Nothing in the history has been
rewritten to use the new name.

## Compatibility

Six things are the contract. `tests/test_compat.py` fails when one of them
disappears, so removing or renaming any of it takes a deliberate edit to that
file - which is the point.

| Surface | What is promised |
|:---|:---|
| Slash commands | A command that exists keeps its name and keeps meaning what it meant |
| `/set` settings | A setting name in `config.py` is public the moment it exists, because `/set` derives its list from there |
| Tool names | Model-facing, and written into saved sessions - a rename breaks replay, not just a prompt |
| State layout | `~/.aetheris/`: `sessions/`, `memory.json`, `settings.json`, `permissions.json`, `mcp.json`, `history`, `skills/` - and `AETHERIS_HOME` to move all of them. `~/.localchat` and `LOCALCHAT_HOME` are still read, and the old directory still wins where it exists |
| Project files | `.permissions.json`, `.mcp.json`, `skills/<name>/SKILL.md`, read from the working directory first |
| Library | The names in `aetheris.__all__` - `MCPServer`, `MCPError`, `start_shell`, `ShellSession` - their parameters and methods, and that `import aetheris` loads nothing else |

Not promised: anything else inside `aetheris.*`. The modules are an
implementation, not an API. A piece moves into `__all__` when it works on its
own, and out to a package of its own only when someone needs it there.

---

## 1.6.0 - 2026-12-29

- **An updated plugin is told from a new one.** It is still asked about, since
  its code is another, but as `plugin claude-mem 17.20.7 → 17.20.9`, with whether
  it starts the same commands as the version you were asked about before. One that
  only has the same name, from somewhere else, is not called an update.
- **Windows: agents in one project no longer lose a message now and then.**
  When two of them wrote at the same moment, "access denied" for a lock that was
  just being let go was taken for a directory that cannot be written, and the
  board was written without it. It is waited for now, as is a board that another
  agent is reading. A message that could not be written is no longer reported as
  delivered.
- **Windows: a sandboxed command could get out through `.git`.** The folder
  could be renamed and another put in its place, whatever in it was read-only,
  and the next git you typed ran the programs that one named. Aetheris' own git
  refused it. `.git` is held open now from the first sandboxed command
  on, so nobody can rename or delete it until aetheris ends or
  `/set SANDBOX off`.
- **macOS and Linux: the same by moving the project itself.** `.git` was kept in
  place, but the folder it is in could be moved away as a whole, to where no rule
  names it - on macOS always, on Linux with a folder around the project added by
  `/add-dir`. None of the folders above `.git` can be moved in the sandbox now.
- **`/remote on lan` opens a remote that is already on to the network.** It said
  `Remote control is ON` and left it on this machine only. It moves now, behind a
  new link, and says that the old one no longer opens anything.
- **A half-typed line is no longer left on screen as if it had been sent.** When
  the prompt was closed for a moment under it - with Attacca, right after Esc,
  by the end of the stopped turn - the line stayed above and came back in the
  box, and stood there twice once it was sent.
- **Hangul in the typing box while a turn runs.** The syllable being composed
  shows in the box: the terminal's cursor is there now, not in the answer. On
  Windows keys are read as at the prompt, and Enter on an unfinished syllable
  sends the line with it.
- **The wheel works while a turn runs**, as at the prompt: what is above the box
  scrolls, the box and the sidebar stay. The answer waits meanwhile and goes on
  when a key is pressed or the wheel is back at the bottom. A drag copies too.
- **Windows Terminal is recognised when it is the default terminal.** Opened
  that way it sets no `WT_SESSION`, so it was taken for the old console: no
  sidebar, and no typing box while a turn runs.
- **The box stays while the model works.** It was gone from Enter until the
  turn was over, and what was typed meanwhile was kept unseen. Now it is at the
  bottom of the terminal the whole time, with what is printed scrolling above
  it; a question takes the terminal for itself and the box comes back after. A
  line sent during a turn that ends before reading it is sent at once as the
  next message, also with another one half-typed.
  What is pasted into it is one text, never sent or run line by line, and
  Ctrl+Z does not stop the program while it is up.
- **Esc stops a tool too**, not only a reply, and the program asks
  `Interrupted · What should Aetheris do instead?`. When the reply asked for
  several tools, neither Esc nor Ctrl+C lets the rest of them run any more.
- **Leaving says how to come back.** Under `Goodbye!` is the command that opens
  this session again, `aetheris --resume <id>`, when it was saved.
- **A tidier first screen.** What a hook says (`systemMessage`) is one grey row
  with whose hook it is, and Ctrl+O opens the rest in its own colours; it was a
  warning whose second line on started at the left edge. A failed hook names its
  arguments and its plugin or file. The line being typed is at the bottom of the
  terminal, with a rule above and below it, gone once it is sent; the menu for
  `/` and `@` opens above it, six rows at a time, so the line stays where it is.
  A note such as `Press Ctrl+C again to quit` is shown where the mode is. The
  banner is `model`, `workspace` and `loaded`, with `rules` and `memory` when
  there are any. The mode line has a pause of two blocks, `▌▌`, for its `⏸`,
  which Windows Terminal drew as an emoji over the next letter. What is typed
  and sent starts at the left edge, `❯ like this`, outside the margin of the
  answers.
- **The prompt comes first.** Start-up waited for the SessionStart hooks, for
  Ollama to say what the model can do and, with Attacca, for every MCP server.
  All of it now runs behind the open prompt, and what went wrong is said above
  it. A line sent before that is over waits for the hooks and the model, and a
  turn for the MCP servers too; Ctrl+C skips the wait.
- **A quicker start on Windows with Ollama.** Windows tries `localhost` as
  `::1` first, where Ollama does not listen, and takes two seconds to give up
  on a closed port. Start-up paid that twice, and twice more with Ollama off:
  3.5 or 7 seconds. `OLLAMA_HOST` is now `http://127.0.0.1:11434` unless you
  set it, a daemon on this machine gets half a second to take a connection,
  and one that is off is asked once. If yours listens on `::1` only, `/set
  OLLAMA_HOST http://[::1]:11434`.
- **A settings file broken by hand no longer loses what it said.** One comma
  too many in `permissions.json` took every deny rule with it, and start-up did
  not say so. `settings.json`, `sidebar.json`, `permissions.json`, `hooks.json`
  and `mcp.json` are now copied when they read well, and the copy is used, and
  said to be, when they do not. A broken `providers.json` is said too.
- **`/restart`.** Starts Aetheris again in the same terminal, in the same
  conversation and with the same options: after `/update`, or an edit to
  `sidebar.json`. It asks first when jobs, shells, loops or an unsaved
  conversation would be lost.
- **`/changelog`.** What is new in the version you run and in the ones after
  it, read from GitHub.
- **Sidebar sections of your own.** `SIDEBAR_CUSTOM` in
  `~/.aetheris/sidebar.json` makes a section from a text, a file - its first
  lines or its last, as many as you say - or what a command prints, looked at
  again as often as you say. See [docs/configuration.md](docs/configuration.md#the-sidebar).
- **Choose what the sidebar shows, and in which order.** `/set SIDEBAR_SECTIONS
  todo,mcp,context` draws those three from the top and turns the others off;
  the names are `context`, `todo`, `agents`, `jobs`, `mcp` and `files`. On a
  short terminal the last ones are cut first, so the order also decides what
  stays. The `SIDEBAR` settings are now saved in `~/.aetheris/sidebar.json`, a
  file short enough to edit by hand. Values already in `settings.json` still
  count, and move over when `/set` changes them.
- **Plugin marketplaces and Claude's plugin directory.** `/plugin marketplace
  add` takes a Claude Code marketplace - `owner/repo`, a git URL, a
  `marketplace.json` address or a folder - and `/plugin search`, `install`,
  `update` and `uninstall` work from it without Claude Code: `./path`,
  `github`, `url` and `git-subdir` sources, fetched at their pinned commit,
  which is 315 of the 316 plugins in `claude-plugins-official` (the other
  runs a program to make itself, and is refused). The list behind
  claude.ai/plugins is searched too, through an API that is not documented:
  the first use says so and asks, and the answer is kept. Every plugin is
  still shown and asked about before anything of it runs. At a terminal,
  `/plugin` opens Claude Code's plugin screen - Discover, Directory,
  Installed, Marketplaces and Errors tabs, searched as you type, Enter to install,
  update, turn off or remove.
- **Manifest component paths.** `skills`, `commands` and `agents` in
  `plugin.json` or a marketplace entry are read with Claude Code's rules
  (`skills` adds, the other two replace), and so is `strict`. Three plugins
  in `claude-plugins-official` - `amd-skills`, `box`, `learn-with-coursera` -
  name their skills only there, and gave nothing here before.
- **Language servers from plugins.** A plugin that declares `lspServers`
  (Claude Code's format - `.lsp.json`, or inline in `plugin.json` as all of
  Claude Code's `*-lsp` plugins do) now works here as it does there, checked
  side by side against Claude Code on rust-analyzer: an edit is not held up,
  and the new issues its server finds - in other files too, marked
  `(elsewhere)` - reach the model before its next request in Claude Code's
  words; the model gets a read-only `lsp` tool for definitions, references,
  hover, symbols and call hierarchy, answering as Claude Code's does. The server starts the first
  time it is needed; `/plugin` shows whether it runs, or why not. Files no
  server handles keep the linter.
- **Moving to another PC: `/backup` and `/restore`.** Choose which parts of
  `~/.aetheris` go - settings, providers and models, API keys, MCP servers
  and login tokens, permissions, hooks, memory, skills, commands, plugins,
  sessions, input history - into one owner-only zip, and which of them to
  bring in on the other machine. Keys and tokens travel in plain text, so
  choosing them is warned about and asked twice. On Windows the zip has its
  folder's permissions, not owner-only ones.
- **`get_url` through r.jina.ai.** `/set GET_URL_READER jina` reads pages as
  markdown through r.jina.ai (the URL is sent there; `JINA_API_KEY` raises
  its limits), falling back to a direct fetch. Off by default.
- **How long a tool has run.** The spinner says `Running (12s)`, offers
  `Ctrl+B to background` where the call can move, and comes back after an
  approval, counting from the answer; a moved call's result ends `running in background (b3)`.
- **Long tool calls move to the background.** A `run_cmd`, MCP, `search_web`,
  `get_url` or `call_api` call still running after `AUTO_BACKGROUND_SECONDS`
  (30) becomes a background job - or at once, on Ctrl+B - and the turn goes
  on, so you can ask for something else; the result arrives when it ends,
  through the same `b1` jobs, `/tasks`, `read_background` and `end_process`.
  A moved MCP call may run for `MCP_BACKGROUND_TIMEOUT` (an hour), and
  stopping it sends the server `notifications/cancelled`. Your own `!command`
  and a sub-agent's calls are never moved.
- **`/update` on Windows when the launcher is held.** When Windows will not
  let the running `aetheris.exe` be moved aside even after a few tries,
  `/update` offers to finish after you quit: a new window waits for Aetheris
  to close, moves the launcher aside and runs pip, and stays open on failure
  with the command to run again.
- **Ctrl+O opens only what was cut.** At the prompt it no longer clears the
  screen and draws the conversation again: each hidden thought, cut argument
  and cut result opens where it is, and everything else - the logo, MCP
  lines, token lines - stays as it was. The status line says it is expanded.
- **Windows command output no longer vanishes after Ctrl+O.** Lines ending in
  CR LF were recorded as blank rows, so collapsing put blanks where the
  output had been.
- **`/model` and `/connect` lists move with the arrows.** A long model list
  was numbered rows above a prompt, and its first rows scrolled off the top
  of the screen; it is now the same arrow-key list `/sessions` uses. Ctrl+C
  there says "Cancelled." once, not twice.
- **Long lists leave the screen as it was.** One taller than half the terminal
  opens on a screen of its own, where it scrolled the output away. The mouse
  works in lists and in the viewer, and a long `/mcp` listing opens as a list.
- **Shift+Tab changes the mode while the model works**, not only at the prompt.
- **`/effort` offers what the Ollama model takes**, as Ollama lists it, and a
  level it does not take is not sent.
- **An MCP server that needs a login says so.** One that connects without it and
  then refuses every call was shown as connected; it is `not signed in` now.
- **Less waiting in a long session.** With the sidebar open every key counted the
  whole conversation again, and the hooks of one event ran one after another;
  they run at once now, as in Claude Code.
- **`/update` no longer calls a finished install failed** on a Windows console
  that is not UTF-8, and `/doctor` no longer takes a terminal for a pipe.
- **`/clear` shows what its hooks said.** SessionStart and SessionEnd
  messages were printed and then wiped with the screen; they now appear
  under the new banner.
- **The end-of-turn bell rings once.** It was kept in the screen record
  with the text, so every scroll that redrew that row rang it again.
- **A long approval box folds.** What a command is fed on stdin was cut at
  200 characters in the question, so the end of a script could run unseen.
  The box now shows the first and last lines and counts the ones between;
  Ctrl+O, or a click on it, opens it in place and folds it again.
- **"Always allow" means what was shown.** `a` saved a pattern, so allowing
  `rm build.log` also allowed `rm build.log -rf src`. It is saved as an exact
  rule now, written `=command`, and is not offered for a command that is fed
  something on stdin.
- **Guards see what a call really does.** Rules and hooks are asked about an
  MCP tool by its full name however the model shortened it, about the file a
  copy or move writes and not the folder, and about a path without the space
  the model put in front of it. A guard hook is asked about every file of a
  `multi_edit`, and about `copy_file` and `move_file` as a Write. A deny on
  `Read` covers `search_in_file`, `find_symbol` and `git_diff` too. A hook that
  allows a `multi_edit` and rewrites one of its files has the call refused, where
  its rewrite was dropped and its yes kept.
- **Deny rules hold while the rules are read again**, where a sub-agent's call
  could fall in between and meet none. The record of what you trust is read
  past a byte order mark, which made it look empty and be written over.
- **A command that uses a secret is asked about, in auto mode too.** A call
  with a `.env` value filled in ran like any other. You are asked now, and
  where nobody can answer - `-p`, a background sub-agent - it is not run. The
  answer can be kept: for a `call_api` as the host that key may go to, for a
  command as exactly that command. `/secrets` lists what is hidden, what may go
  where and the calls that were not run, and runs one of them later.
  `/set SECRET_USE` can be `ask`, `blind` (it runs, the model gets the exit
  code only) or `deny`. See [docs/permissions.md](docs/permissions.md#a-command-that-uses-a-secret).
- **More of what is secret is hidden from the model**: a `.env` in any folder of
  the project, values over several lines, a value printed URL-encoded or in
  base64, the password inside a URL, and other credential files - `.npmrc`,
  `.netrc`, `credentials.json`, private keys, also those in your home folder. An
  auto-commit that would add a known secret is not made. None of it is complete
  protection, and the docs say what it does not cover.
- **Secrets stay out of the model's sight in three more places**: the output
  of the project's check, a `.env` an instructions file names, and the diff
  `/deepthink` reviews.
- **The start-up question shows all of it**: the hosts a `.env` secret may be
  sent to, an MCP server's environment and folder, and which of its tools run
  unasked. It also asks about a project file that turns off a plugin of
  yours; until you trust it, the plugin stays on.
- **A file changed while a question was open is left alone.** Saved in an
  editor meanwhile, it was written over, and `/undo` could not bring it back.
- **`providers.json` and `memory.json` are not lost to a typo.** A file that
  does not read is kept as `*.unreadable`, where the next write replaced it,
  and two sessions no longer write over each other's keys.
- **A long turn stays in the window.** Results read earlier are cut, and then
  the middle summarised, before every request of a turn and not once before
  it; Ollama dropped the request being worked on to make room.
- **No command outlives the harness.** SIGTERM, a closed terminal and Ctrl+C
  during a sub-agent stop the commands that are running, and Ctrl+C drops a
  question the sub-agent had open, which took what you typed next for its
  answer.
- **Auto-commit leaves a merge as it is.** An edit of a file in conflict told
  git the conflict was resolved, with markers still in the file.
- **`/undo` takes `pages/[id].js` as a name**, not a pattern that also matches
  `pages/i.js`.
- **The sandbox and a repository inside the project.** The harness's own git,
  which runs outside the sandbox, no longer runs in a submodule or nested
  clone, whose config a sandboxed command can write. Changes there are not
  committed; `/undo` takes them back from a copy.
- **A sandboxed command that goes on running cannot turn the harness's git.**
  It could change `.git` between the check and git itself - a `commondir`, a
  `HEAD` moved away, a new `.git` - and have a program of its choice run outside
  the sandbox. git is now tied to the repository that was checked, and refused
  where such a command could still make a settings file, there yet or not. Nor
  does a commit of a sub-agent's work run git inside its submodules any more.
- **The project's `.git` is read-only in the sandbox, all of it.** Only its
  config and hooks were, and that protection was gone as soon as you ran
  `git config` or `git push -u` yourself: a sandboxed command still running
  could then put a program in the config, for the harness's git and yours to
  run. **`git add` and `git commit` by the model now need `sandbox: false`**, so
  you are asked; auto-commit works as before.
- **A sub-agent's work is not deleted when git may not look at it.** With the
  sandbox on and a sparse checkout, its worktree was reported as unchanged and
  removed. It is committed now, and left in place wherever git cannot be asked.
- **`git.exe` out of a project is not run on Windows.** The harness looks for
  its own programs on PATH alone.
- **`search_web` checks every redirect** before it follows it, `call_api`
  sends a payload that is a list or a plain value, and a search finds files
  in dot folders with ripgrep as without.
- **`-p` with a `--resume` that finds nothing** says so on stderr; stdout is
  the answer alone.
- **A remote others can reach always asks for the code.** `REMOTE_HOST` set
  by hand to `0.0.0.0` or a network address opened the session to whoever had
  the link; only `/remote on lan` asked. `REMOTE_PAIR never` still turns it off.
- **An `@name` a background command printed attaches nothing.** The note that
  it had ended was read like a typed line, so its output could pull a file in.
- **A new file follows your umask**, where it was always readable by everyone.
- **`/undo` cannot reach an earlier session's edit** that happened to run
  under the same process id.
- **A sandboxed command no longer fails** because another program's socket went
  away as it started.
- **It reads on a light terminal.** The terminal is asked for its background
  when the app starts (`COLORFGBG` where it does not say, a Windows console
  included). A diff's rows are near white on a light one and darker than before
  on a dark one, with the number, the sign and the changed words marked
  stronger; the values on the welcome screen, which nearly vanished on white,
  take the terminal's own text colour, and a warning, an approval or a result
  has a darker shade there.
- **Code in an answer has a colour of its own.** Inline code, bullets and
  numbers were in the accent, so a file name looked like a command to type.
  Hints that name a command or a key are out of the dimmest colour.
- **The thinking star breathes** instead of snapping back, and says how long the
  model has been thinking: `thinking… (12s)`. The logo for a narrow terminal is
  drawn in the solid blocks of the wide one.
- **The phone shows a diff's colours.** `/remote` read a background as text
  colours, so an added row was green on nothing and a removed one unmarked. The
  page also has the terminal's palette now, not one of its own.
- **Half a file no longer replaces a whole one.** A reply that ran into
  `NUM_PREDICT` or the end of the window handed over its last tool call as if
  it were finished: a `write_file` cut in the middle was written, and one that
  had lost its path was told it never sent one. The call is not run now, and
  you and the model are told which limit it was. An empty reply with the same
  cause no longer passes for a model that had nothing to say.
- **The system prompt follows the model.** `/model` to one with the other tool
  protocol left the old prompt in place, so the tools were described twice, in
  two formats - or, the other way round, not at all. An Ollama too slow to
  answer once at the start is asked again at the next turn.
- **Copied hashes stay out of files.** Lines a model copied from `read_file`
  as `1fa|text`, without the number, went into the file like that. Adding
  lines is explained in the prompt and in the error for an edit that names no
  place.
- **`50:1fa|` names line 50**, as `50:1fa` does. The `|` left on the end was
  read as a quote of an empty line, and the edit refused because "the file has
  changed", next to the very anchor that was sent.
- **An edit that keeps failing the same way is told so**, whatever its
  arguments: from the second time with what to send instead, and from the
  fourth it counts towards ending the turn.

## 1.5.0 - 2026-12-14

- **Sub-agents side by side.** Two or more `spawn_agent` calls at the start
  of one reply run at the same time and report back in the order they were
  asked for. Their streams are not drawn; approval questions reach you one at
  a time, and their file changes take turns so `/undo` still reads one
  history.
- **Sub-agents in the background.** `spawn_agent` takes `background`: a job id
  at once, the report when it ends, through the same `b1` jobs, `/tasks`,
  `read_background` and `end_process` as a background command. It cannot ask
  anything, so a call that needs approval is refused to it.
- **`/rewind` can take the files back too.** When the turns it takes back
  changed files, it lists them and asks; `y` undoes their AI commits and
  snapshots newest first through `/undo`'s own checks, stopping at a file
  changed since or a commit that is not theirs.
- **Saying something while the model works.** A line typed during a reply
  and sent with Enter is queued and handed to the model before its next
  step in the same turn; if the turn ends first, it is sent as the next
  prompt. Enter used to only put the line back in the box. A `!` or `/`
  line is not said to the model: it waits and runs as a prompt of its own.
- **Tool calls go back to OpenAI and Ollama in their own shape.** With native
  tools, earlier calls and results are sent as `tool_calls` and `tool`
  messages instead of `<tool_call>` text; the history itself is unchanged.
  Anthropic and Gemini keep the text, since a call sent back there must carry
  signed reasoning the history does not keep.
- **A side panel on wide terminals.** Past 120 columns a 42-column panel on
  the right shows the session title, context use, the todo list, running
  sub-agents, background jobs and shells, MCP servers, the files this
  conversation changed, and the folder and branch - each section only while
  it has something in it. It never reaches the scrollback. `/set SIDEBAR off`
  turns it off; see `docs/configuration.md`.
- **Long output opens in a viewer.** A report taller than the terminal -
  `/help all`, `/diff`, `/context` and the like - opens in a scrolling viewer
  (arrows, PgUp/PgDn, Home/End; `q` or Esc closes) and leaves one line behind.
  Long `/skills`, `/mcp` and `/plugin` lists open as a list to move through;
  `/plugins` works as `/plugin`.
- **What a listing printed survives a resize and a resume.** The output of
  commands that only report is kept beside the transcript and saved with the
  session. Commands that can print a key or a token are never kept.
- **`/sessions` and `/rewind` are lists.** At a terminal `/sessions` lists
  every saved session to open, delete or rename with the arrows, and
  `/rewind` with no number lists the prompts to go back to.
- **`!` output shows its first lines.** Five lines and how many more, instead
  of 600 characters; Ctrl+O shows all of it.
- **`/mcp disable` and `/mcp enable`** turn one server off or on, kept in
  `MCP_DISABLED` in `settings.json` rather than in the server's own file.
- **Every skill is a slash command.** `/<skill>` and a plugin's
  `/<plugin>:<skill>`, as in Claude Code, with what follows as `ARGUMENTS`. A
  command file of the same name still wins.
- **Claude Code's own skills and MCP servers.** Those in `~/.claude/skills`
  and those added with `claude mcp add` are offered in the start-up trust
  checklist, one row each, and used only after a yes.
- **`v` in the trust checklist** shows a cut-short hook or MCP command in
  full before you answer.
- **Aider's polyglot benchmark.** `bench/polyglot.py` runs its 34 Python
  exercises with Aider's prompts and two tries, and reports `pass_rate_1` and
  `pass_rate_2`; see `docs/benchmarks.md`.
- **Claude Code's run flags.** `--model`, `--max-turns`, `--allowedTools`,
  `--disallowedTools` and `--append-system-prompt`, for one run, with nothing
  saved. A bare disallowed tool name is taken out of the model's sight.
- **Claude Code's instructions files.** The copy of the instructions file
  under `.claude/`, the personal local one beside it, and `@path` imports are
  read as Claude Code reads them - imports from inside the project only, for
  a project's file. `/set READ_CLAUDE_MD off` leaves Claude Code's files to
  Claude Code. See `docs/configuration.md`.
- **Two deny rules that let calls through.** `Bash(git push *)` did not
  refuse a bare `git push`, and `mcp__github` refused none of that server's
  tools. Both now mean what they mean in Claude Code, in permission files
  and in `--disallowedTools` alike.
- **Unapproved fetches stay off tailnet addresses.** `get_url` and
  `search_web` refused private addresses but not `100.64.0.0/10`, where a
  Tailscale tailnet's machines answer. Anything that is not global is now
  refused; `call_api`, which asks, still reaches it.
- **An instructions file cannot bring in the rest of the machine.** Git
  keeps symlinks, so a cloned instructions file (Claude Code's personal local
  one included) could point at any file, and its text went to the provider.
  One whose real path is outside the project is no longer read. All `@path`
  imports together stop at 40 files and 80,000 characters, and a repository
  at the home folder (dotfiles) no longer makes all of home the project a
  downloaded folder may import from.
- **`/rewind` leaves another branch's AI commits alone.** After a branch
  switch it counted an older AI commit there as the dropped turns' work, and
  `y` undid it. Only commits made on top of the point, after it, count now.
- **An `/undo` that fails halfway says where it stopped.** A full disk or a
  read-only folder used to leave some files back and some not, with nothing
  said. It now names both, and the next `/undo` finishes the rest - unless
  what is left cannot even be noted (a full disk, a checkpoint folder that
  cannot be written); then it is set aside.
- **`--max-turns` holds for the whole run.** A Stop hook or a deepthink stage
  started the count again, and a run cut short could print the previous
  prompt's answer with `-c`. The ceiling now covers every turn of the run,
  and the answer is only what this turn said.
- **The side panel survives its folder being deleted.** Every print raised
  once the working folder was removed under the session.
- **A long command output is kept whole.** The model is still shown the
  newest `CMD_OUTPUT_CHARS`, and is told where every line is saved, so it can
  `read_file` the start instead of running the command again.
- **Three more of Claude Code's hook events.** `PostToolUseFailure` runs
  after a call that failed, in place of `PostToolUse`; `PermissionRequest`
  can answer an approval question before anyone is asked - not one that
  must be asked whatever the mode; `SubagentStart` adds context to a
  sub-agent's brief.
- **Hook matchers follow Claude Code's rule.** Names alone are an exact list
  split on `|` or `,`; anything else is a regular expression matched anywhere.
- **A sub-agent's model is its own.** One on another model used to switch the
  session's provider and model for as long as it ran; it now runs on an
  instance of its own. The sub-agent depth, the per-call "allowed" flag, a
  question nobody answered and the pictures waiting to be shown are kept per
  agent rather than per process, so one agent's state cannot leak into another.
- **A guessed path is pointed at the real one.** `read_file` on a file that
  does not exist names the project's files of the same name. gemma4:e4b, sent
  looking for a `config.ini` three folders down, read `./config.ini` and gave
  up 5 times in 5; told where it was, it found it 5 times in 5.
- **A copied listing row no longer writes its anchor into the file.** A
  model that pasted one `21:373|` row from `read_file` among lines it wrote
  fresh got `21:373|    def ...` in the file - a SyntaxError. A prefix whose
  hash proves it was copied is now dropped from what `edit_file`,
  `write_file` and `run_python` write, however few rows carry one.
- **No false linter alarm on files below the top folder.** The syntax check
  ran in the file's folder but was handed the path relative to the project,
  so it could not open the file, and every clean edit under `src/` came back
  "Fix them before going on".
- **`-p` no longer stops after ten tool calls.** `MAX_TOOL_CALLS` asked
  whether to carry on, and under `-p` input is closed, so the answer was
  always no - even with `--auto-allow`. `--max-turns` is `-p`'s ceiling.
- **Broken arguments Ollama refuses no longer end the run.** When Ollama
  cannot parse a native call's arguments it ends the stream with an error;
  that went out of the turn as a failure. The model is now told the call
  could not be read and makes it again, as with any other provider.
- **Four harder benchmark tasks.** `bench/run.py` adds a file buried in
  subfolders, a search through a 30 KB file, a rename across two files and a
  fix guided by failing checks (`--tasks hard`), since gemma4:e4b passes the
  first seven every time.

---

## 1.4.0 - 2026-12-06

- **Claude Code's hooks run here.** A `"hooks"` object in
  `~/.claude/settings.json`, a trusted `.claude/settings.json` or
  `settings.local.json`, or a trusted plugin is read in Claude Code's format:
  `PreToolUse`, `PostToolUse`, `UserPromptSubmit`, `Stop`, `SubagentStop`,
  `SessionStart`, `SessionEnd`, `PreCompact` and `Notification`, with Claude's
  stdin JSON, exit code 2, `decision`, `permissionDecision` and
  `updatedInput`. A rewritten call goes through the harness's guards and the
  permission rules again. `CLAUDE_COMPAT` (on) turns it off. See
  `docs/hooks.md`.
- **Claude Code's agents and plugins.** `spawn_agent` runs the agents in
  `.claude/agents/` and `~/.claude/agents/` (`tools`, `model`), and a plugin -
  Claude Code's installed ones or a folder added with `/plugin add` - brings
  its skills, commands, agents, hooks and MCP servers. Nothing of a plugin is
  used until you say yes to it, and a new version or another folder is asked
  about again - so a plugin trusted under 1.3 is asked once more, while one
  refused then stays refused (`/plugin` says so). At a
  terminal every undecided plugin and project file is one checklist: the
  arrows move, Space checks, `a` checks them all, Enter on Approve decides.
  The welcome's skills row is cut to the terminal's width (`+5 more`).
- **Hooks run the way Claude Code runs them.** An entry with `args` (exec
  form) starts `command` directly with those arguments and the path
  placeholders filled in; the args used to be dropped, so `python3` ran
  alone, which on Windows opened the Microsoft Store at every start and
  `/clear`. On Windows a shell-form hook runs in Git Bash, or PowerShell
  when there is none or `"shell": "powershell"` says so; cmd.exe knew
  neither `${CLAUDE_PLUGIN_ROOT}` nor a `.sh` script.
- **Claude Code's names in rules and matchers.** `Bash(git push:*)`,
  `Edit(/src/**)`, `Read(~/.ssh/**)` and `WebFetch(domain:example.com)` mean
  here what they mean there: `:*` is a prefix, `Edit` covers every tool that
  writes, `//`, `~/` and `/` anchor a path, and a domain is matched against
  the host. A native write deny such as `write_file(*/.env)` now also holds
  for `copy_file`, `move_file` and `edit_notebook`, but not `delete_file`:
  add `delete_file(...)` to stop a removal. Hooks are told the current tool
  names (`Agent`, `TaskStop`) and a matcher with an old one (`Task`,
  `KillShell`) still matches.
- **A sandbox for what the model runs.** `/set SANDBOX on` confines
  `run_cmd`, `run_python` and auto-verify: writes only in the project, the
  `/add-dir` directories and a scratch dir, and no network unless
  `SANDBOX_NETWORK` is on - bubblewrap on Linux, `sandbox-exec` on macOS, a
  low-integrity token on Windows (no network block there). With the tool
  missing a command is refused, never run bare. `sandbox: false` runs one
  command outside, and always asks. A repository's `.git` config and hooks
  stay read-only, so the harness's own git cannot be turned into a way out.
  See `docs/running-commands.md`.
- **Files that run commands are not for tools to write.** Besides
  `~/.aetheris/`'s control files, `~/.claude/settings.json` and a trusted
  plugin's `hooks/hooks.json` and `.mcp.json` are refused to every file tool.
- **A better working brief for the model.** The system prompt gains a
  "How to work" section: settle what is asked, finish all of it, check it
  by running it, stay inside the request, and end with a report that says
  what was not checked. Retrying stops after the same error twice, the
  safety rule names the irreversible commands it means, and a surprising
  tool result is reported rather than smoothed over. `/compact` summaries
  now keep the goal, decisions, files, commands and results, and next
  steps under fixed headings, with paths and errors quoted exactly.
- **Vim keys in the prompt.** `/set VIM_MODE on`: Esc for normal mode, `i`
  back to insert, and the line under the prompt says which. Shift+Tab, Ctrl+O
  and pastes still work in insert mode.
- **Pasting a picture.** Ctrl+V (Alt+V in Windows Terminal) reads a copied
  image from the system clipboard and puts it in the box as `[Image #1]`; it
  goes to the model the way `@shot.png` does. With no picture on the
  clipboard it pastes the clipboard's text instead; in vi normal or visual
  mode Ctrl+V stays visual block. No clipboard at all - over SSH, or no
  display - and the key says so and leaves the box alone.
- **`/doctor`.** One screen of what is wrong and how to fix it: Python and the
  version, whether the provider answers, config files that will not read or
  wait to be trusted, MCP servers, `git`/`rg`, the clipboard, the terminal and
  the status line command.
- **A status line of your own.** `STATUS_LINE_COMMAND` is run with the session
  as JSON on stdin, and its first line is drawn over the mode line. The keys
  are Claude Code's, and with `CLAUDE_COMPAT` on (the default) Claude Code's
  own `statusLine` from `~/.claude/settings.json` is used when this is empty.
- **`/undo` works without git.** Outside a repository, or with `/autocommit`
  off, each write tool's files are copied to `~/.aetheris/checkpoints/` just
  before it runs, and `/undo` puts this session's newest checkpoint back -
  never one another terminal in the same project made. As with the git path,
  a file that changed after the tool wrote it is not overwritten.
- **Lint on edit.** A `.py` file a tool writes is checked right away - ruff if
  installed, else pyright, else a syntax check - and the problems come back
  with the tool's result, so the model fixes the line before building on it.
  The linter runs in the sandbox when it is on, and never with the provider
  keys. `LINT_ON_EDIT`, `LINT_TIMEOUT` and `LINT_OUTPUT_CHARS` control it.
- **A saved setting that cannot be used is said at start-up.** An entry in
  `settings.json` with a value of the wrong kind - `"SANDBOX": "maybe"` - or a
  file that will not parse is listed on the welcome screen with the value in
  force instead, rather than quietly left at the default.
- **A diff at the approval prompt, and keeping part of it.** `write_file` and
  `edit_file` show the change as a coloured diff before asking. When it has more
  than one hunk, `h` asks about each one in turn; only the kept hunks are
  written, and the model is told which were dropped. `multi_edit` stays one
  change, approved or refused as a whole.
- **Jupyter notebooks.** `read_notebook` shows a `.ipynb` as numbered cells
  with plain source and text outputs; `edit_notebook` replaces, inserts or
  deletes one cell, and the harness writes the JSON. Replacing a code cell
  clears its stale outputs. Both use the same guards, approval, `/undo` and
  auto-commit as the file tools.
- **`/sessions` searches the conversation too.** Words that match no title
  are looked for in what the person and the model said, and each hit shows the
  passage it matched. `/load` and `--resume` still match ids and titles only.
- **MCP servers that need OAuth.** An HTTP server answering 401 now says
  `needs a login - run /mcp login <name>`. `/mcp login` runs the MCP
  authorization flow (protected resource and authorization server discovery,
  dynamic registration or a configured `oauth.client_id`, PKCE in the
  browser, `resource` on every request); tokens are stored owner-only in
  `~/.aetheris/mcp-oauth.json`, hidden like the provider keys, and refreshed
  when they expire or are refused. `/mcp logout` forgets them. Over SSH, or
  with no display, no browser is started - Python's fallback is a text
  browser that took over the terminal and wiped the address - and the
  address the person's own browser ends on is pasted in instead. A server
  that fails says so in a few words at start-up (`cloudflare mcp: 401 ·
  /mcp login cloudflare`, `github mcp: timeout`); `/mcp <name>` shows that
  server in full, an HTML error page read as text.
- **MCP servers that take an API key.** `${user_config.NAME}` anywhere in a
  server's entry (a header, `env`, `args`) is filled with a key typed in at
  `/mcp login <name>`, asked at the keyboard only and not shown as it is
  typed. It is stored owner-only in
  `~/.aetheris/mcp-oauth.json` per server and per config file, so a project's
  `.mcp.json` reusing the name does not get it, hidden from tool output, and
  filled in only when connecting. A server still missing one says
  `needs NAME - run /mcp login <name>`; `/mcp logout` forgets the keys,
  also once the `${user_config.*}` has left the entry. A server that wants
  both keys and an OAuth login gets the login in the same `/mcp login`.
  A name ending in `url`, `host`, `endpoint`, `base`, `region`, `user`, `id`
  and the like is a plain value: typed in the clear and not hidden.
- **API keys are typed as `****`.** A provider key at `/connect` and an MCP
  key at `/mcp login` no longer appear on the screen, in the scrollback or in
  the rows Ctrl+O draws again. Backspace works, and the arrow and function
  keys - escape sequences on a terminal, prefixed scan codes on Windows - no
  longer end up inside the key as `^[[D`. End of input partway through a key
  stores nothing, so half a key never replaces one that worked.
- **A question with fixed answers is asked again** until it gets one. An
  approval's `[y/n/a]`, the tool-call limit's `[y/n]` and the rest no longer
  read a typo or a stray Enter as no. The trust prompt is `[y/n]` for the same
  reason: a blank answer asks again instead of declining. `/connect`'s
  numbered lists ask again on a number that is not on the list.
- **A spinner while a tool runs.** A tool that takes longer than 0.3 s shows
  a line with an animation for its kind of work - searching, reading, writing,
  running - and what it is working on. The first thing the tool prints takes
  it away, so approval prompts and command output are never drawn over. The
  thinking spinner is unchanged.
- **The spinner says what the model is writing.** Once a tool call starts to
  stream - as `<tool_call>` text or a native call - the thinking spinner
  turns into the tool's (`Writing app.py · 2.7k chars`) instead of saying
  "thinking" or nothing. A command that runs tests says Running tests, a
  build says Compiling, and a refused request says Retrying while it waits.
- **Ctrl+O works while a reply streams.** It opens the reply's thinking where
  it is, with what was thought so far, and folds it back to one line in
  place - the screen is redrawn without it rather than a line printed about
  it. Keys typed during
  a reply are no longer echoed into the answer; they are put back on the next
  prompt.
- **Edits show their diff under `/automode` too.** The diff was only drawn
  above an approval prompt, so with auto-allow on - where nobody is asked - a
  write, edit or `multi_edit` changed files without showing what changed.
- **The diff is the change, drawn like one.** Each changed line has its number
  and a red or green background across the row, the changed words inside an
  edited line are marked more strongly, and a line above says how much changed.
  The approval box's `from:` / `to:` / `preview:` rows are gone, and the call
  line counts a file tool's text instead of printing it again.
  `/diff 2` and `/diff all` draw their patches the same way.
- **Esc stops a reply** so you can say what to do instead, the way one Ctrl+C
  does, but it never counts towards quitting. Ctrl+O and Esc during a reply
  work on Windows too.
- **The model's questions are a picker, the way Claude Code asks.**
  `get_user_input` used to be a numbered list: type a number, press Enter,
  and pick "Custom Input" first to type an answer of your own. Now ↑/↓ and
  Enter (or a digit) choose, each option can carry a one-line description,
  the last row, Other, is typed into in place, a `multiSelect` question has
  checkboxes, and several questions are tabs that end in a Submit tab showing
  every answer before it is sent. Old-style calls with plain string options
  still work. From a phone, a pipe, or without prompt_toolkit the questions
  stay a numbered list.
- **`SECRET_MIN_LENGTH` reaches the harness's own keys.** A provider or MCP
  key was hidden from tool output only at 8 characters or more, whatever the
  setting said. Lowering the setting now lowers that floor too; raising it
  above 8 does not, so those keys stay hidden.
- **`/undo` takes back a write a `post_tool` formatter touched.** The
  checkpoint noted the file before the hook ran, so `/undo` refused it as
  changed by someone else. And `/sessions` search no longer stops on a
  session file holding something that is not a message.

## 1.3.1 - 2026-11-20

- **`/update` works on Windows.** pip could not replace `Scripts\aetheris.exe`
  while it was the program running the session, and stopped with WinError 32.
  The launcher is now renamed aside before pip runs - Windows allows that for a
  running `.exe` - and put back if pip fails; the old one is deleted on a later
  start. If even the rename is refused, pip is not run and the command to run
  after quitting is shown instead. The fix is in the version that runs
  `/update`, so getting to 1.3.1 itself from 1.3.0 or earlier on Windows still
  takes quitting Aetheris and running
  `python -m pip install --upgrade aetheris` once.

## 1.3.0 - 2026-11-20

Aetheris that works while nobody is typing, and that asks less while somebody
is. `/loop` and `/schedule` send prompts on a timer, `run_cmd` runs a command
in the background and tells the model when it ends, and a sub-agent can work
on another provider's model or in a git worktree of its own. Shift+Tab cycles
the permission modes, with a new `accept-edits`; hooks run the person's own
commands around tool calls; `/compact`, `/diff`, `/fork`, `/init`, `/add-dir`
and user-defined slash commands join the prompt, and `multi_edit` and
`find_symbol` the tools. Most of the rest is the security pass: a cloned
project's `.mcp.json` and `.permissions.json` are asked about before they are
used, `get_url` stays on public addresses, credentials stay out of the
conversation, and `/undo` puts back exactly what was there. One promised
surface changed in how it is used - those two project files are read only once
trusted - and nothing in the Compatibility table was removed or renamed.

- **Permission modes, on Shift+Tab.** `manual`, `plan`, `accept-edits`,
  `deepthink` and `auto` are one cycle at the prompt, and the mode in force is
  shown under it; `/mode` lists or picks one. `accept-edits` is new: writes,
  edits, copies and moves inside the project run without asking, while
  commands, deletes, paths outside the project and anything under a `.git` -
  git runs what its config and hooks name - still ask. A mode changes this
  session only.
- **`multi_edit`**: several edits, in one file or across several, made all
  together or not at all - one approval with the whole diff, one commit, one
  `/undo`. Every edit is anchored to the lines `read_file` gave, so two edits
  that change a file's length can be sent together.
- **`/btw` answers in a panel of their own**, dismissed with Esc, Enter or
  Space, instead of streaming into the conversation it was meant to stay out
  of.
- **`/btw` can be kept.** `f` on the answer panel adds the question and the
  answer to the conversation as a turn; Esc, Enter or Space still dismiss it
  unkept. Either way the session is saved at once, so an aside asked just
  before leaving is in the record Ctrl+O and `/load` draw from - it used to be
  saved only with the next message.
- **`/sessions delete` and `/sessions rename`.** Pick a saved conversation from
  the list and delete it, after a yes, or give it a new title. The open one is
  never deleted, and a typed name cannot reach a file outside `sessions/`.
- **`/loop`, `/schedule` and `/tasks`.** A prompt sent now and on an interval,
  or once at a time, typed into the prompt only when it is empty and never
  mid-turn. They last as long as the session. `/tasks` lists them with the
  background commands, `/tasks stop` ends one. A date and time that has
  already passed is refused rather than run at once.
- **Background commands.** `run_cmd` takes `background`, returns a job id at
  once, and the model is told when the command ends - before its next request
  mid-turn, or by a turn of its own at an empty prompt (`BACKGROUND_WAKE`). A new
  tool, `read_background`, reads one's output; `end_process` stops one.
  `BACKGROUND_MAX_JOBS` and `BACKGROUND_OUTPUT_CHARS` bound them. What the
  model is told when one ends is redacted like any tool result.
- **Sub-agents: the model, and a worktree.** `spawn_agent`'s `model` takes
  `provider:model` to run the job on another provider, refused up front when
  that provider cannot be used; `SUBAGENT_MODELS` lists the choices in the
  system prompt. `isolation="worktree"` runs it in a git worktree on a branch of
  its own, kept afterwards only when it changed something. Work that cannot be
  committed there - no git identity on the machine - is left in the checkout
  and named in the report, never removed with it.
- **`/init` and `/add-dir`.** `/init` has the model write the project's
  instructions file, or improve the one there, and the system prompt reads it
  as soon as that turn ends. `/add-dir` makes another directory part of the
  project for the session: reads there are not asked about, and accept-edits
  covers it.

- **Hooks.** `~/.aetheris/hooks.json` and a trusted `.hooks.json` run the
  person's own commands before a tool call (`pre_tool`, which can refuse it),
  after one (`post_tool`, whose complaint is added to the result) and when a
  turn ends (`turn_end`). `match` is a permission rule. The call arrives as
  JSON on stdin, with no provider keys in the environment. A project's file is
  asked about like `.mcp.json`. `/hooks` lists them - see `docs/hooks.md`.
- **`/compact [focus]`** summarises the conversation when the person decides
  to, not only when the window is nearly full, and keeps the last exchange.
  The focus tells the summariser what it must keep in full.
- **Instructions files follow the repository.** The conventions file (the
  same four names as before) is read in every directory from the top of the
  git working tree down to the current one, so a terminal in `src/` keeps the
  repository's rules. One in `~/.aetheris/` holds the person's own and is read
  in every project. Each file is cut at 20,000 characters - see
  `docs/configuration.md`.
- **`/connect` pulls a missing Ollama model.** A model the daemon does not
  have is offered for download, with a progress line, instead of only being
  told to run `ollama pull`.
- **`find_symbol`**, the 45th tool: where a function, class or method is
  defined anywhere in the project, with its signature and class, from a
  Tree-sitter symbol table cached per file. `references=true` adds where the
  name is used as an identifier, leaving out comments and strings.
- **Your own slash commands.** A prompt saved as
  `~/.aetheris/commands/<name>.md`, or in a project's `.aetheris/commands/`,
  is `/<name>`, with `$ARGUMENTS` and `$1`..`$9` filled in from what follows
  it. A file cannot replace a built-in. `/commands` lists them.
- **`/diff`** shows what the AI committed since the harness started: each
  commit with lines added and removed per file, `/diff <n>` for one patch,
  `/diff all` for the net change. The person's own commits are left out.
- **`-p --output-format stream-json`** writes the turn as it runs, one JSON
  object per line: `start`, `text`, `tool_use`, `tool_result`, and a final
  `result` that is the `--json` report. `--output-format json` is `--json`.
- **`/fork [title]`** carries on in a copy of the conversation under a new id;
  the original stays saved as it was, for `/load`.
- **Ctrl+O shows the whole conversation**, every thought and tool result in
  full, and the next press puts the screen back exactly as it was. The record
  is saved with the session, so a loaded conversation has its thinking too, and
  a reply whose thinking was hidden says "thought for 2.3s · Ctrl+O shows it".
- **`run_python` keeps its files per session**, in
  `~/.aetheris/vm/session-<pid>`, removed on exit or `/clear`, and a call that
  wrote files says they are there and not in the project.
- **Auto-verify finds tests without a config file.** A `test_*.py` or
  `*_test.py` marks a Python project, so a directory of `calc.py` and
  `test_calc.py` has its tests run after an edit.
- **`-p` draws nothing but the answer.** The spinner, thinking and token line
  went to stderr; now only a question or a warning does, and `--verbose`
  draws the turn as plain text.
- **A second compression no longer loses the first.** The summary already in
  the system prompt was left out of what was summarised, so it was replaced
  by a summary of only what came after it.

Security and data-safety fixes. One of them changes how a project file in the
Compatibility table is used: `.mcp.json` and `.permissions.json` are still read
from the working directory, but now only once they have been trusted.

- **A symlink out of the project is not searched.** `search_in_file`,
  `find_symbol` and `find_files` read the project without asking, and followed
  a link into `~/.ssh` to quote what it pointed at.
  Files whose real path is outside the project are now left out.
- **A message that begins like a command is a message.** `/system`, `/export`,
  `/load` and `/skill` matched as a bare prefix, so "/systemd keeps
  restarting" set the persona to "d keeps restarting" and "/exporter" wrote a
  file called "er". Each now matches its whole name only.
- **`/export` never writes over a file.** `/export README.md` replaced the
  README with the conversation. It now refuses a name that exists, as `/copy`
  already did.
- **`get_url` reaches public addresses only, and asks before a long URL.** It
  runs without a question, so a page that told the model what to fetch could
  reach this machine, its network or `169.254.169.254` (a cloud VM's
  credentials), and a URL carrying a file it had read sent the file away.
  Now every hop of a redirect is resolved and refused unless public
  (`URL_ALLOW_PRIVATE` to change that; `call_api` asks and goes anywhere), a
  URL over `GET_URL_QUIET_CHARS` characters is asked about, the pages
  `search_web` reads follow the same rule, and a `search_web` query is capped
  at `SEARCH_QUERY_MAX_CHARS`.
- **The planning stages refuse MCP tools that write.** Deepthink's read-only
  stages blocked the built-in tools that change things and let every MCP tool
  through, so a server's `write_file` could edit during planning. An MCP tool
  now counts as changing things unless its server marks it `readOnlyHint`.
- **No file tool writes the harness's own controls.** `settings.json`,
  `permissions.json`, `hooks.json`, `mcp.json` and `trusted-configs.json` in the
  home decide what may run, and a tool allowed to write files could rewrite
  them - `AUTO_ALLOW` on, `run_cmd` allowed. They are now refused to every file
  tool, through a symlink too and under `/automode`, as `providers.json` was.
- **Credentials in your environment stay out of the conversation.** `run_cmd`
  keeps them (so `gh` and `aws` work), but `env` printed every `GH_TOKEN` and
  AWS key to the model and the provider. A variable whose name says it holds a
  credential is now `[hidden: $NAME]` in every tool result.
- **`run_cmd(git *)` no longer covers git running another program.** The rule
  the docs used as an example allowed `git -c core.pager='sh -c ...'`,
  `git config alias.x '!...'`, `rebase --exec` and `submodule foreach` with no
  question. Those options and subcommands now go to the approval prompt unless
  the rule names them.
- **A signing setup cannot stall an AI commit.** With `commit.gpgsign` on, git
  asked for a passphrase in the middle of a tool call, and no git call had a
  time limit. AI commits are now unsigned, and every git call has a 60-second
  ceiling and `GIT_TERMINAL_PROMPT=0`.
- **`/tdd` refuses the shell detour.** The test files were locked to the file
  tools only, so `sed -i`, a redirect or `git checkout` through `run_cmd`
  edited the test anyway. A command that names a locked test file and writes
  is now refused too.
- **A relative allow rule works on Windows.** The resolved path was measured
  from the working directory as spelled, which on Windows is often an 8.3 name
  (`RUNNER~1`) that `realpath` writes out in full, so `edit_file(src/*)` covered
  nothing and every such call was asked about. Both ends are now resolved.
- **A project's `.mcp.json` and `.permissions.json` are asked about first.**
  A cloned repository's `.mcp.json` started its commands at launch with the
  person's environment filled in, and its `.permissions.json` could allow
  `run_cmd` outright. Each is now shown and asked about (`Trust this file?
  [y/N]`). A yes is kept in `~/.aetheris/trusted-configs.json` against the
  file's sha256, so a changed file is asked about again; a no lasts the
  session. An untrusted permission file keeps its `deny` rules. Under `-p`
  nothing is asked and an untrusted file is not used.
- **`get_url` is never handed a secret.** It runs without an approval prompt,
  yet `{{env:NAME}}` in its URL was filled in from `.env` - so one line of
  prompt injection could send a key anywhere. It now refuses a placeholder and
  points at `call_api`, which asks.
- **Auto-verify is approved like `run_cmd`.** It runs the project's tests,
  including test code the model just wrote, so it is asked about once per
  project and session, honours `deny` rules, and no longer gets the provider
  keys in its environment.
- **`/undo` restores what was there.** The AI commit swept up the person's
  uncommitted changes to the same file and `/undo` took them with it; an
  untracked file the AI overwrote was deleted by `/undo`. The content before
  each write is now kept as a git object and put back exactly. A file name
  that is not ASCII came back from git quoted, so `/undo` of a Korean file
  name did nothing and said it had.
- **Permission rules match the file, not the spelling.** `write_file(*/.env)`
  missed `.env`; `edit_file(src/*)` allowed `src/../../etc/passwd`; an allow
  on `copy_file`'s source let it write `dst` anywhere; a symlink led out of an
  allowed directory. Paths are normalised, resolved, and every path a call
  names must be allowed.
- **Reading outside the project asks.** `read_file`, `list_dir`, `view_image`
  and the code-structure tools ask before reading outside the working
  directory.
- **Writing through a symlink keeps the link.** An atomic write replaced the
  link with a separate file and left the target unchanged.
- **Remote control.** The `Host` check took any hex-letter name such as
  `deadbeef.cafe` for an IP address; it parses addresses now. Three wrong
  pairing codes also shut that address out for `REMOTE_LOCKOUT` seconds, so
  codes cannot be cycled through three guesses at a time.
- **Ollama, stopped or missing a model.** A stopped daemon is one error with
  how to start it, not three retries of httpx's words - on Windows too, where a
  closed port takes two seconds to refuse - and a model that was never pulled
  is no longer shown as connected.
- **A small window no longer compresses every turn.** At `NUM_CTX` 12k the
  reply reserve left about 4k tokens for a prompt that needs 7.8k, so every turn
  announced the limit and summarised. The reserve is capped at a quarter of the
  window, and a prompt too big for it is said once.
- **Answers wrap by display cells** at a space, with later rows hung under the
  text after a bullet or number, so Korean is not cut mid-word at the last
  column.
- **The mouse wheel scrolls in place** and leaves the drag selection working; a
  blank line in a thought copies as a blank line, not its border.
- **Ctrl+C at a settings question says "Cancelled."**, and the startup panel
  counts new files apart from modified ones.
- **Removed: the April Fools banner and `/aether`**, which opened a website on
  one day a year. It was never listed or documented.
- **Removed: `requirements-lock.txt`**, a freeze of one machine with 32
  packages this project does not use. `requirements.txt` is the one list.
- **The welcome banner fits a 20-row terminal** with the prompt_toolkit tip.
- **A paste reads `[Pasted text ...]`** rather than `[Copied text ...]`.

---

## 1.2.0 - 2026-11-11

Aetheris without a person at the keyboard, and a small model that loses its
way less often. `aetheris -p` answers one prompt into a pipe, and
`bench/run.py` measures models on that; a refused request is retried, the
same call made over and over is stopped, and `move_file`, `find_files` and
`update_todos` replace what a small model used to get wrong in several steps.
The terminal gained `/rewind`, `/btw`, `/copy`, `/context`, `/effort` and
`/update`, and nine switches folded into `/set` - the old names still answer.
A CP949 file can be read and edited, a gzipped Anthropic stream is no longer
read as an empty reply, and a drag can be carried past the top of the screen
and reaches the clipboard on WSL and inside GNU screen. Everything is additive: nothing in the Compatibility table moved.

- **The local model stays loaded.** Requests to Ollama carry
  `OLLAMA_KEEP_ALIVE` (`30m` by default). Ollama's own five minutes ran out
  during a long test run, and the next turn spent tens of seconds loading the
  model again.
- **Temperature and seed for Ollama.** `OLLAMA_TEMPERATURE` and `OLLAMA_SEED`
  are unset by default and then not sent at all, so the Modelfile still
  decides. A low temperature suits tool calls; a fixed seed makes a measurement
  repeatable. `/set` gained its first settings that can be absent:
  `none` unsets one.
- **A refused request is tried again.** A 429, a 5xx or a connection that
  dropped before answering is retried up to `PROVIDER_RETRIES` times (3),
  after 1, 2 and 4 seconds or as long as `Retry-After` asks. One overloaded
  moment used to end the turn - and under deepthink, a chain of a dozen
  requests. A reply that has started arriving is never started over: it has
  already been printed.
- **`move_file`.** A small model renamed a file by reading it, writing it
  under the new name and deleting the old one, and dropped a step often
  enough to matter. One tool does it now. A tracked file moves with `git mv`,
  so auto-commit records a rename, `/undo` puts the old name back, and the
  history follows the file. It asks first, refuses to overwrite, and respects
  another agent's claim on either path. Auto-commit also learned to commit the
  old name of a moved file, which `git add` refused as matching nothing.
- **A bell when a long turn ends.** A turn of `TURN_BELL_SECONDS` (30) or
  more rings the terminal bell as it finishes, so it can be left running in
  another window. Not after Ctrl+C, and never into a pipe. 0 turns it off.
- **Headless: `aetheris -p "..."`.** One prompt in, one answer out, for a pipe,
  a script or CI - and for measuring, which needed a person at the keyboard
  for every run. Piped input is appended to the prompt. The work is drawn on
  stderr and stdout carries the answer alone, or with `--json` one object
  with the text, every tool call and how it ended, tokens and seconds.
  `--auto-allow` runs tools without asking. The session is saved like any
  other, and `-c` / `--resume` combine with `-p`. The thinking spinner no
  longer animates into something that is not a terminal.
- **`bench/run.py`.** The five tool-calling tasks and two edits README's
  model table was measured on, run N times each through `aetheris -p`, graded
  from what actually happened and saved as JSON. `--compare` holds a run
  against an earlier one; `--seed` makes runs repeatable. They used to be run
  by hand, which told "works" from "does not" and nothing finer.
- **`search_in_file` searches the project.** It opened every file under the
  working directory, so a search spent its hundred results on `dist/`, a lock
  file and a minified bundle. Now only what git would show is searched -
  tracked files and untracked ones `.gitignore` does not exclude - binaries are
  skipped, `glob` narrows it (`*.py`, `src/*.ts`) and `context` shows lines
  around each match. ripgrep does it where it is installed, and the fallback
  gives the same answer without it.
- **`find_files`.** `list_dir` shows one level, so a small model looking for
  `config.py` went down the tree a directory per call and often gave up first.
  `find_files("*.py")` finds names at any depth, a pattern with a `/` matches
  the path, `.gitignore` is honoured, and it stops at 200 and says how many
  there were.
- **The same call, over and over, is stopped.** Only a *refused* tool asked for
  again was caught. The commoner loop is allowed - the same file read a fifth
  time, the same `ls` - and ran until the tool budget asked the person. Now
  the third identical call in a request carries a warning and the fourth is
  not run; that refusal joins the refusal count, which nudges once and then
  ends the turn. A file written in between starts the count again, because
  "test, fix, test" is progress, and an empty `send_input` polling a running
  command is left alone.
- **`update_todos`.** What a small model loses first on a long job is its
  place - it does step three twice, or stops after four. It can now write the
  plan as a checklist the harness keeps with the session; before every request
  the open items are put back in front of it, on what is sent rather than in
  the stored conversation, and only while something is left.
- **Nine switches are `/set` now.** `/deepthink`, `/planmode`, `/automode`,
  `/autoverify`, `/autocommit`, `/autotitle`, `/think`, `/fullcontent` and
  `/record` were each a setting under a second name - nine more rows in
  `/help` for what `/set DEEPTHINK on` already did. `/help` and the menu show
  `/set` alone. The old names still answer exactly as before - for this
  session only - and say once that `/set` is the way that lasts. `/set
  AUTO_VERIFY on` now retries a check that turned itself off, and `/set
  PLANMODE on` starts an Attacca plan job, as the commands did. Commands that
  take an argument, like `/tdd`, are unchanged.
- **`/help` is six commands.** It printed every row - forty of them - and
  the six a first session needs were somewhere in the middle. A bare `/help`
  now shows `/connect`, `/sessions`, `/set`, `/undo`, `/clear` and `/exit`,
  the `@` and `!` prefixes, and how to see the rest: `/help all` is the old
  list, keys included. Typing `/` still opens every command as a menu.
- **README is a page.** It was 2,550 lines; what a newcomer needs - install,
  run, the six commands - is now the 150-line front page, and the rest moved
  unchanged into `docs/`, one file per subject and each linked from it.
  `test_docs.py` reads the two together, and fails if README grows past 150
  lines or a link stops opening.
- **The metadata says what is tested.** The classifiers stopped at 3.13 while
  3.14 was being run, and said "OS Independent" about the one module written
  per platform. They now list 3.10 to 3.14 and Linux, macOS and Windows, and
  CI tests 3.14.
- **The source release can check an install.** It carried `tests/`, but not the
  CHANGELOG, `docs/` or `bench/` three of them read, so the suite failed from
  an unpacked sdist. It now holds every tracked file, and
  `.github/check_dist.py` - run on every push and before every upload -
  refuses a wheel missing a module or carrying the tests, an sdist missing a
  file, and classifiers that disagree with the CI matrix. The tests stay out of
  the wheel: half the size of the package again, for something one
  `pip download` fetches.
- **A small typed library.** `py.typed` ships, and `aetheris` exports four
  names that work on their own: `MCPServer` and `MCPError`, an MCP
  client with no SDK, and `start_shell` and `ShellSession`, a command that can
  be answered while it runs. They are the sixth surface `test_compat.py`
  pins. `import aetheris` still loads nothing - each is imported when first
  used. See `docs/library.md`.
- **`/rewind`.** A turn that went wrong stayed in the context, and a small
  model wrote its next answer on top of the failed calls and the abandoned
  plan; asking it to ignore them only added to the pile. `/rewind` puts the
  conversation back as it was before the last prompt - or the last `n` - and
  the prompt back in the box. The history is restored from a copy taken before
  each prompt rather than cut at a user message, because tool results and
  nudges are user messages too and compaction rewrites the list mid-turn. The
  files stay as they are; the AI commits those turns made are listed for
  `/undo`.
- **`/btw <question>`.** A passing question asked as a message stayed in the
  context for the rest of the session. This one is answered from the
  conversation and then dropped: no tool runs, nothing is saved, and the
  request is the conversation unchanged plus the question, so the provider's
  cache still covers it.
- **`/copy [n] [file]`.** A code block is drawn in a frame and wrapped to the
  window, so the terminal's selection took the frame along and stopped at the
  top of the screen. `/copy` takes the latest answer - or one of its code
  blocks - as it was written, to the clipboard tool and the terminal both, or
  into a new file.
- **A context window per model.** One `NUM_CTX` for every model compacted a
  hosted model that takes a million at 49k, and asked a small local model for
  more than its GPU had. A hosted model that reports its window - Anthropic,
  Gemini, many OpenAI-compatible servers - now uses it, and `/context
  <tokens>` sets any model's by hand, kept per model in `providers.json`.
  Ollama still defaults to `NUM_CTX`: what a model was trained to hold is not
  what the GPU has room for.
- **`/effort [level]`.** A hosted model's reasoning effort could not be set at
  all. `/effort` sends Anthropic's `output_config.effort`, OpenAI's
  `reasoning_effort`, Gemini's `thinkingLevel` or Ollama's `think`, with the
  levels each one takes, kept per provider. Only a turn's requests carry it:
  a six-token yes or no told to think hard spends the six on thinking.
- **`read_file` reads part of a file.** `start_line` and `end_line`, with the
  real line numbers and anchors. A file cut for length was cut mid-line, gave
  the half line an anchor, and had no way past the cut; it is now cut between
  lines and says where to read on. `offset` and `limit` - a count of lines,
  as another harness's read tool takes them - are understood too; `limit`
  used to be dropped, and the call read to the end.
- **Independent calls in one reply.** The prompt said to make one call and
  wait, while the loop has always run every call in a reply in order. Reads,
  listings and searches that do not depend on each other may now go together;
  a call that needs another's result still waits for it.
- **Deepthink names all six stages at the start.** A capable model given
  "plan" with no word of a build to come built in the same breath, through
  `run_python` when the editing tools were off. Stage 1 now says what the six
  are and that early work skips the stages that check it.
- **Ctrl+O shows the last turn uncut.** Arguments are cut to 120 characters as
  they scroll past, results to 600, and thinking is hidden unless
  `SHOW_THINKING` is on. Ctrl+O at the prompt prints all of it, and puts back
  what was half-typed.
- **`/update`, and a daily check.** A newer version on PyPI is mentioned once,
  between turns; `/update` installs it with pip, pipx or `uv tool`, whichever
  installed this one, after showing the command and asking. A git checkout is
  told to `git pull`. `UPDATE_CHECK` turns the check off. Versions compare as
  releases: `1.1` is `1.1.0`, and 2.0.0 is newer than 2.0.0rc1.
- **A CP949 file can be read and edited.** Korean saved by older Windows
  editors is CP949, and read as UTF-8 it was "Cannot read file" and nothing
  else. `read_file` now falls back to CP949 - strictly, so a file that is
  neither is still refused - and says so. `edit_file` and `write_file` write
  such a file back in CP949, as they already kept its line endings: saved as
  UTF-8, a one-line edit would have changed every Korean line in it. A
  character CP949 cannot hold is refused with nothing written.
- **A gzipped event stream is read.** Anthropic compresses its stream, and
  the reader went to the body as it came off the wire: a reply that arrived
  in full was parsed as bytes with no `data:` line in them, and the turn
  ended in "the model reasoned but said nothing" with no error to say why.
  The stream is decoded now, still one event at a time.
- **A drag goes on past the top of the screen.** Turning the wheel with the
  button held handed the mouse back to the terminal, and the drag was dropped:
  nothing longer than the window could be selected. Now the wheel scrolls the
  drag - the rows above the prompt are drawn back from what was printed, the
  last 5,000 rows - and holding the button at the top edge scrolls it a row at
  a time. Letting go copies all of it and puts the screen back. A button let
  go over the prompt's own rows ends the drag too, rather than leaving it held.
- **A drag reaches the clipboard on WSL and inside GNU screen.** With
  Windows left off WSL's PATH there was no `clip.exe` to find, so a drag
  relied on OSC 52 alone - and GNU screen keeps that escape for itself. The
  note said "copied" and the clipboard was empty; a right click pasted
  nothing. `clip.exe` and PowerShell are now found where Windows keeps them,
  OSC 52 is passed through screen to the terminal outside it, and when only
  the terminal was asked the note says it was sent rather than copied.
- **Ctrl+C says how to leave beside the prompt.** "Press Ctrl+C again to
  quit" is drawn on the right of the row being typed at, where a drag says
  what it copied, instead of on a line of its own - every press used to push
  the conversation up a line. At an open prompt the first press clears the
  line (Up brings it back) and keeps the prompt open. The window for the
  second press is a second, not five. A `!command` or an Attacca call that
  caught its own Ctrl+C no longer leaves the cancellation owed, which closed
  the next prompt the moment it opened.

---

## 1.1.0 - 2026-10-14

Attacca is the headline: a machine that cannot run a model of its own can
pair with an agent hosted there and keep every tool call here, under the same
rules a local model works under. The rest is the terminal being easier to
live in - a drag copies what was said rather than the gutter beside it, a
paste is shown as its size, Ctrl+C stops before it leaves, and resizing the
window redraws the conversation.

### Attacca: an agent somewhere else, the tools here

For a machine that cannot run a model of its own. `/connect attacca` pairs this
machine with [Attacca](https://attacca.cc) by an eight-character code, and from
then on a turn goes to an agent hosted there - Qwen among the models on offer -
while every tool it calls runs here.

Attacca is not a model, so this is not one more wire format. It runs the agent
loop on its own servers and reaches back over Zyris, its websocket protocol,
whenever it wants a file read or a command run. So connecting to it changes who
drives a turn. `chat_turn`, compaction, `/deepthink` and the session titles all
step aside for it; what stays is everything that touches this machine.

- **The same rules.** A call from Attacca's agent goes through `dispatch_tool`
  exactly as a local model's does: permission rules, approval prompts, the
  `.env` vault, `/undo`, the file claims on the agent channel. The agent sees
  the harness's own tool table, MCP tools included, minus `spawn_agent` and
  `view_image`, which only mean something to the local loop.
- **The narrowest grant that works.** Five scopes - `agents:read`,
  `sessions:read`, `sessions:write`, `events:read`, and `jobs:write` for plan
  mode - and a `zc_` credential
  saved owner-only like an API key, or read from `ATTACCA_CREDENTIAL`. A
  credential revoked in Attacca is forgotten here, with the way to pair again.
- **Reachable between turns.** An agent in Attacca's web app can use this
  machine while the prompt waits. The call closes the prompt, says it came from
  outside, meets the same rules, and gives back whatever was half-typed.
- **Stopping is honest.** Ctrl+C stops the turn on Attacca too, keeping only as
  much of the answer as reached the screen.
- **`/usage` asks Attacca.** Context, input, output and credits for the
  session, as Attacca meters them. The local graph had nothing to draw and its
  context estimate counted only the questions and final answers kept here:
  "no data" and ~8,700 tokens for a session Attacca had metered at 864,077.

`pip install "aetheris[attacca]"` - two packages, `websockets` and `msgpack`,
that nothing imports until Attacca is the provider.

Checked against attacca.cc itself, not only the spec: pairing, the parameter
shapes, how its events name this machine's tools, and when a turn has ended.
That last one was wrong at first - attacca.cc reports the session's state the
moment a stream opens, which is "not running" before the message goes in - and
`tests/test_attacca.py` now plays exactly that.

### Attacca: what a turn is doing, and the questions it asks

Checked on attacca.cc.

- **What it is thinking, in a line.** Attacca titles each reasoning block and
  heads each stretch of work by rewriting the event; those titles now appear
  (`✻ …`, `▾ …`), once each however often the event is rewritten. The last
  ones land after the turn has ended, so the turn listens up to two seconds
  more for them.
- **Questions answered inside the turn.** The agent's `question` waits on the
  server for the next message, and the prompt only came back once the turn
  ended - so the turn sat until the server gave up. The options are now put to
  the person at once, and the answer goes back with its question.
- **Errors, reports and sub-agents.** An `error` event is shown instead of
  dropped; `report_result` reads as the run's result; a sub-agent shows when it
  starts and when it is done or failed.
- **The project, told to the agent.** The session preamble carries the
  project's conventions file, the skills catalogue and the `.env` names - what a
  local model is told in its system prompt, which Attacca's agent never sees.
- **Closing the window stops the turn.** SIGHUP and SIGTERM mid-turn cancel it
  on Attacca first, instead of leaving it running and failing every call.

### The harness's own keys, out of the model's reach

`providers.json` held every API key in plaintext, and nothing kept a model
with `read_file`, `cat` or `env` away from it - one call and the key was in the
conversation, at the provider and in a session file.

- **Hidden in everything a model is shown.** Saved keys, keyring keys and the
  provider variables in the environment read as `[hidden: anthropic key]` in
  every tool result, `@` attachment and `!` output. Never filled back in, so
  it cannot be sent anywhere; `SECRET_REDACT` does not switch it off.
- **`providers.json` refused to every tool**, ahead of the permission rules
  and `/automode`, by any path that resolves to it. A write would otherwise be
  the way round: a `base_url` pointed elsewhere sends the key there.
- **The model's commands start without the provider keys** in their
  environment (`run_cmd`, `run_python`). A `!` command keeps the whole shell.
- **The OS keyring, optionally.** `pip install "aetheris[keyring]"` keeps
  saved keys in the Keychain, the Credential Manager or the Secret Service,
  and moves existing ones out of the file at the next start. No keyring, or
  `AETHERIS_KEYRING=off`: the file at 0600, as before. A keyring that does
  not answer within 10 seconds - gnome-keyring on WSL, waiting on an unlock
  prompt it has nowhere to show - is skipped for the rest of the run, with a
  warning at startup, instead of hanging it.
- **Closed to other accounts.** The home directory is created 0700, an
  existing default one is closed at startup, and sessions are written 0600.
  They used to be 0644 in a 0755 directory.

### A reply nobody counted is not a line of zeros

`stream_reply` used to record and print a token line for every reply, counted
or not. A provider that reports no counts now gets neither, instead of
`tokens: 0 in · 0 out` and a zero row in `/usage`.

### Resizing the terminal redraws the conversation

A terminal does not reflow what was printed for another width: narrower, every
rule, table and code frame wrapped into a second ragged line; wider, the
transcript stayed in the left part of the window. Now a resize under the prompt
clears the screen and its scrollback and draws the banner and the conversation
again at the new size, the way `--resume` replays one. It waits for the size to
settle, so a dragged edge is drawn once; whatever was half-typed is put back;
and a resize during a turn is redrawn when the prompt returns. Output that never
entered the conversation - `/help`, a listing - is not kept and does not come
back.

### A replayed conversation looks like the one that was had

`/load` used to print the session below whatever the screen already held, and
the replay drew turns as nothing had drawn them: `!echo 1` as a message reading
`[Shell] $ echo 1`, the harness's own notes to the model as if typed, the files
an `@` attached pasted under the line, and every answer after the tools it had
called instead of before. Now `/load` clears the screen and draws from the top,
as `--resume` does, and each turn is drawn the way it was live.

### Ctrl+C at the prompt says goodbye again

Pressed at the prompt, Ctrl+C left through `asyncio.run` - past the main
loop's goodbye and shutdown - and printed `Task exception was never retrieved`
with a traceback on the way out. The prompt runs as a task so it can be raced,
and asyncio raises a `KeyboardInterrupt` from a task out of the event loop
rather than to whoever awaits it. It is now handed back and raised where the
main loop catches it.

### `/set KEYRING_ENABLED`

`AETHERIS_KEYRING=off`, as a setting. Switched off, the saved keys move into
`providers.json` (0600) at once, rather than at whatever saves next; switched
on, they move back into the keyring. The environment variable still switches
it off when set, and `/set` says so instead of appearing to work.

### A server started in the background no longer freezes the harness

On Windows, `start /b node server.js > server.log 2>&1` hung the harness for
good: the tool call never returned, and on an Attacca node every call after it
went unanswered. cmd hands everything it starts every inheritable handle it
has, so the server held our output pipes open after cmd had exited. The
command was then taken for one waiting at a prompt, and closing it closed
pipes that another thread was still reading - which on Windows waits for that
read to finish, and the server never printed again. Now a command is over when
its shell is, whatever it left running, and only the thread reading a pipe
ever closes it.

### Ctrl+C stops what is running; a second one leaves

One Ctrl+C used to end the program from anywhere - half-way through an answer,
with a command still running. It now stops the thing that is running and gives
the prompt back: the reply being written, a tool, a `!command`. The
conversation keeps what was said and done up to then. Pressed again within
five seconds it exits, and Ctrl+D still exits at once. The reply that was
stopped is no longer read to its end in the background either - the request
under it is closed.

### `/sessions` opens what it lists

Finding a session and loading it were two commands, with an id read off the
first and typed into the second. `/sessions` now numbers its list and asks
which to open: a number, a few letters of a title - which narrow the list when
they fit several - or Enter to stay. `/sessions <title>` opens a single match
straight away, and `/load` on its own is the same picker.

### A long line keeps its rail

A thought longer than the window wrapped with its `│` on the first row only,
so the rest read as text from outside the box. Thoughts, tool results, tool
arguments and quoted lines are now cut to the window before they are drawn -
by terminal cells, so Hangul counts double and colour codes count nothing -
and every row gets the mark.

### Attacca: the web app's messages, plans, and the session's own title

- **Messages sent from the web app are shown here.** A message typed into
  Attacca's web app, on the session this terminal is in, closes the prompt and
  is drawn as a turn - the line, its answer as it streams, the tools it runs
  here - and both are kept in the conversation. Ones sent while the terminal
  was away are read back from the last event it had drawn. Ctrl+C there stops
  following, not the turn.
- **A plan can be approved.** A plan handed back by Attacca's plan mode is
  drawn in full: Enter approves it, anything typed is what to change.
- **The session title is Attacca's.** Sessions driven by Attacca were saved
  untitled; they are now filed under the title Attacca gives them.
- **The plan is shown.** `/usage` names the account's plan and its balance,
  and the cost line under each answer names the plan its share is of.
- **An answer said in parts is kept whole.** An agent that spoke, ran a tool
  and spoke again had only its last part saved - and shown, after a resize.

### A drag selects the thought, not the `│` beside it

Selecting a thought with the mouse took the `│` in front of every row, and a
drag down an answer ran on into whatever was printed under it. A terminal
selects cells and cannot be told what they are, so while the prompt is open the
mouse is now the program's (`MOUSE_SELECT`, on by default).

- **By block.** A drag that starts in a thought highlights the thought and
  stops at its last word; one that starts in an answer stays in the answer.
- **Only the text.** No gutter, no margin, no frame around a code block.
- **As it was written.** A line the terminal wrapped is copied as one line,
  and so is a thought this program cut to fit.
- **Copied on release**, by the platform's own tool (`clip`, `pbcopy`,
  `wl-copy`, `xclip`) and by OSC 52, which is what works over SSH.

**What it costs:** a terminal reports all of the mouse or none of it. So the
first turn of the wheel hands the mouse back to the terminal - that notch is
lost, the rest scroll as always - and the next key pressed takes it again. The
terminal's own selection needs Shift, and right-click paste is done by the
program instead, since the terminal's stops. `/set MOUSE_SELECT off` puts it
all back.

### A paste is shown as its size

More than a line of pasted text filled the box with itself. It is now shown as
`[Copied text Line:3 Chars:100]` and sent as what it was. A single short line
is typed, as before.

### `/set RETURN_SHELL_OUTPUT`

A `!command` and its output have always joined the conversation. Off, they are
run and shown and kept from the model. With Attacca they never reached the
agent at all - it is sent one message a turn - so they now go in front of the
next message. The banner over a `!` line says which of the two will happen; it
used to say "not sent to the model" either way.

### Attacca: its own plan mode, and the artifacts it makes

- **`/planmode` enters Attacca's plan mode.** The next message starts a
  plan-mode job: the agent investigates, the plan is drawn here, Enter
  approves it. This needs one more scope, `jobs:write`; a machine paired before
  is told once to pair again, and plans the old way until it does.
- **`/artifacts`.** What an agent filed with `job_create_artifact` is shown
  under the call - title and first lines - and in full by `/artifacts`. One
  that is a page rather than text is opened in the browser.

---

## 1.0.0 - 2026-10-06

Three things, and the version number is about the third. The session can be
driven from a phone; the harnesses running in one project can talk to each
other while they work; and the project is called Aetheris.

### Remote control: one door into the session that is already running

A harness is a terminal, and a terminal is somewhere you have to be. The moment
a request takes minutes rather than seconds - a `/deepthink` pass, a suite the
model is chasing - the two things you need are *what is it doing* and *yes, go
ahead*, and both are behind a keyboard you have walked away from. Worse than
slow: a turn that stops at `Allow? [y/n]` on a screen nobody is looking at has
hung, and nothing says so.

`/remote on` prints a link. Open it on a phone and you are at the prompt - the
transcript as it is printed, a box that types into the same loop the keyboard
types into, and the approval prompts themselves, with buttons.

The rule that makes it a control rather than a viewer: **a question is asked
wherever the person driving the turn is.** A line typed on the phone marks the
turn, and every blocking question in the harness - the approval prompt,
`get_input`, `submit_plan_for_approval` - now goes through one place that knows
which that is. Both are still printed on the terminal, so the person at the
desk can read what was asked and what came back. Nobody answering inside
`REMOTE_ASK_TIMEOUT` is a no.

What is behind the link is a shell, so: off until `/remote on`; loopback unless
`/remote on lan`, which says what it is doing in as many words; a token made
when the door opens, printed once, never written to disk and gone when it
closes - 128 bits on loopback, 256 for `lan`, which is the one that crosses a
network somebody else is also on; a `Host` that is not this machine refused
before the token is read; wrong tokens counted per address and shut out after
`REMOTE_MAX_BAD_TOKENS` of them; and the mirrored transcript redacted the way
the model's copy is, so a `.env` value that is on your screen because *you* ran
`!cat .env` does not go out over the wire.

And you are told who is there. The first request from an address, and the first
wrong token from one, arrive at your prompt the way another agent's message
does - `◆ 192.168.0.14 opened the remote link.` On a shared network the
question worth answering is not whether somebody *could* get in but whether
they did, and nothing else here can answer it.

**Over a network the link is not enough on its own.** A browser that arrives
over `lan` is shown a box rather than the transcript: six digits, printed in the
terminal the harness runs in, good for two minutes and three guesses. Type them
on the phone and it gets a session of its own; anything else stays outside.
That is a second factor rather than a second copy of the first - the link
crosses the network and can be photographed, read aloud or left in a history,
and the terminal cannot. `REMOTE_PAIR` chooses when it is asked (`lan`,
`always`, `never`) and `/remote forget` drops every browser that has paired.

**`/remote qr`** draws the link as something to point a camera at, because
nobody types forty-three random characters into a phone twice. Black modules on
a white ground the harness paints itself, so it scans in any terminal theme.
There is no library behind it: `qr.py` is a byte-mode encoder in the stdlib,
level M, versions 1 to 9. `tests/test_qr.py` reads each symbol back the way a
scanner does - the mask out of its own format bits, the zigzag, the blocks - and
checks that every block still satisfies its Reed-Solomon parity, which is one
check over the format bits, the placement, the block tables, the interleaving
and the arithmetic at once.

It is plain HTTP, which on loopback is the whole story and over `lan` is a
network you are choosing to trust. There is deliberately no TLS and no account:
from anywhere else, forward the port over `ssh -L`.

`REMOTE_PORT` and `REMOTE_HOST` are ordinary settings, and `/set REMOTE_PORT
9000` at a prompt with a remote already open *moves* it - new token, new link,
printed on the spot - rather than waiting for a restart.

### Fixed, from a read of every file in the tree

Seven faults, each with a test that fails without its fix.

- **An anchor on line 0 was applied instead of refused.** `_anchor_problem`
  looked for the first out-of-range line number with `next(..., 0)`, so the one
  value it could not report was the one it was looking for. `0:<hash>` skipped
  the range check, fell through to the hash comparison - which indexes
  `lines[0 - 1]`, the *last* line of the file - and a hash that matched made
  the anchor "verified". `_edit_by_anchor(start=0)` then assigns to
  `lines[-1:0]`, an empty slice, so the replacement was **inserted** near the
  end of the file and reported as `[Success] line 0 replaced`. A write nobody
  asked for, under a success message, is exactly what invariant 5.12 exists to
  prevent.
- **The refusal that hands back the lines it meant could itself raise.**
  `38|print()` carries no hash and is refused with what those lines actually
  say, so the next call can be right without a `read_file` round trip. It built
  its example from `numbers[0]` unconditionally, so a call naming one real line
  and one imaginary one - enough for a listing, not enough to index - raised
  `IndexError` out of the handler, and the model was told `edit_file raised
  IndexError` instead of being shown the anchors it was missing.
- **A damaged session file could not be reopened.**
  `skills.loaded_skill_names` asked every entry for a key without checking it
  was a dict, the way `mcp_client.loaded_in` beside it does. One bare string in
  the list raised `AttributeError` out of `app._adopt_session`, which runs
  *before* `_replay_session` - so the resume died earlier than, and in spite of,
  all the care taken to make replaying a holey file survivable.
- **A token that was not ASCII got past the lockout.**
  `secrets.compare_digest` refuses two *strings* when either holds a character
  outside ASCII: it raises `TypeError` rather than answering False. So `?k=%C3%A9`
  left the handler through `handle_error` - the connection dropped with no HTTP
  reply at all, `note_bad_token` was never reached, and the count that leads to
  `REMOTE_MAX_BAD_TOKENS` never moved. An address could knock all afternoon
  and appear at the prompt only as a stream of TypeErrors, which is the one
  warning that module promises on a network somebody else is on. Both sides are
  compared as UTF-8 bytes now. The pairing code had the same fault one factor
  along, because `str.isdigit()` is true of `٣` as well as `3`, and a guess made
  of those raised instead of spending one of its three tries.
- **`/system` lower-cased the persona.** It read its argument off `cmd`, the
  line lower-cased so the command itself can be matched case-insensitively, and
  it is the only command whose whole argument is prose meant to reach the model
  verbatim: "You are a Korean tutor named Minji" was stored as "you are a korean
  tutor named minji". `/export` had it too, and wrote its markdown out under a
  lower-cased spelling of the filename - which on a case-sensitive filesystem is
  a different file from the one asked for. Every other command in the loop
  already reads `user_input`.
- **Setting a persona dropped the important memories from the prompt.**
  `/system` wrote the system message by hand as `persona + SYSTEM_PROMPT +
  summary`, which is everything `_compose_system_prompt` builds except the two
  blocks it adds: the memories marked important (5.15) and this project's note
  titles (5.16). Both went missing until something else happened to rebuild the
  prompt. It composes through `_refresh_system_prompt` now, which carries the
  `<SUMMARY>` across on its own.
- **A sub-agent was offered a tool and then refused it.** `withheld(depth)`
  exists so that the listing, the schemas and the refusal cannot disagree, and
  the refusal in the loop was the one of the three still reading the raw
  `DENIED` tuple. With `SUBAGENT_MAX_DEPTH` raised above 1 - an ordinary `/set` -
  a depth-1 sub-agent was handed `spawn_agent` in its prompt and in its schemas
  and then told it did not have it, so it spent its budget knocking.

`/export` and `/system` are now `_export_command` and `_system_command`
alongside the `/set`, `/agents`, `/remote` and `/vm` helpers they sat between,
which is what makes both testable.

### Fixed, from the first afternoon of it running on Windows

- **A message that arrived while you were at the prompt lost its colours** and
  arrived as `?[38;2;250;189;47m◆ …` instead. Printing above a live prompt goes
  through prompt_toolkit's own console writer on Windows, which hands escape
  sequences to the console as characters; they are handed over as `ANSI(...)`
  now. The agent channel's messages had the same fault and the same fix.
- **Opening the link reported you at your own prompt as an intruder** - twice,
  once for the tab icon and once for the page. A browser fetches `/favicon.ico`
  and friends by itself, without the token; those paths answer 404 and are
  counted as nothing.
- **A phone that locked its screen printed a stack trace** into the middle of
  the conversation: `socketserver` reports a handler's exception that way, and
  a dropped long poll is `ConnectionAbortedError` on Windows. A socket giving
  way is now the ordinary end of a request, and anything that is not one is a
  single line at the prompt.
- **The notice marker was a glyph Windows Terminal cannot draw.** U+26BF, the
  "squared key", is not in its default font and came out as a box. It is `◆`
  now, from the Geometric Shapes block everything else in this interface uses.
- **`/model` from the phone asked the terminal.** `connect` now asks through
  the same place every other blocking question does, and passes its numbered
  list along as buttons. An API key is the deliberate exception: it is not
  typed over plain HTTP, whoever is driving.
- **The page now knows what may be typed into it.** `/` lists the slash
  commands with what each does - the table `/help` renders, served as
  `/commands` - and tapping one inserts it. `!` turns the box amber and says
  it runs on that machine as you, which is the warning the terminal has had
  over its own prompt since the shell escape existed.
- **Eight blank lines sat under the prompt, all the time.**
  `complete_while_typing=True` is what opens the `/` and `@` menus without a
  Tab, and it is also what makes prompt_toolkit hold `reserve_space_for_menu`
  rows free below the cursor - for the whole time somebody is typing an
  ordinary sentence that will never have a menu. The reservation is read on
  every render, so it is earned now: a `Condition` says yes for a line that
  starts with `/` or carries an `@`, and nothing else. Tab still completes
  anything, any time.
- **Everything printed above a live prompt lost its escapes**, on every
  platform - `?[38;2;250;189;47m◆ …` - because `patch_stdout` sanitises what it
  is handed unless it is opened `raw=True`. It is opened `raw=True` now. The
  first pass at this blamed the Windows console and special-cased it; a pty
  said otherwise.
- **The menu's reserved rows outlived the `/` that earned them.** Deleting the
  slash left the completion state open, and the reservation answers to either
  that or the condition, so the band stayed until Escape. The buffer now closes
  a menu the line has stopped asking for.
- **A line typed while the model worked could answer a question.** It already
  reached the next prompt - the terminal buffers it - but a mid-turn approval
  prompt would take it as its answer, unseen. The keyboard buffer is emptied
  before a question is asked, and the person is told their line was set aside.
- **The tool-call-limit prompt asked the terminal even when a phone was
  driving.** It is the one blocking question that never went through
  `ask_the_driver`; a remote-driven turn stopped there with nothing on the
  phone to say why. It goes through it now, with its two answers as buttons.
- **The page was a wall of grey.** The transcript was stripped of colour on
  its way out; it now keeps the terminal's `ESC [ … m` and the page paints it.
  Every other escape is still removed before sending, and text only ever lands
  as `textContent`, so nothing that arrives can be markup.
- **The prompt itself was being mirrored.** With a remote open before the
  prompt was built, prompt_toolkit drew through the mirror, so every render -
  the bare `❯`, the menu, the redraw after each keystroke - went to the phone.
  The prompt is pointed at the real stream now and the tee sits inside
  `patch_stdout`, where it catches what the program prints and not what the
  renderer draws.
- **Colour that spanned lines was lost.** The banner opens with one escape and
  closes four lines later; published by the line, everything between came out
  white. The page carries the state from line to line, as a terminal does.
- **`/exit` from the page is refused.** It is the one command the link cannot
  undo from where it is typed.
- **A line sent from the page appeared twice** - once echoed locally and once
  when the harness printed it at the prompt and the mirror carried it back.
  The local echo is gone; the transcript's own copy is the one you see, exactly
  as the terminal shows it.
- **The page now says what the conversation costs**: tokens against the context
  window and the number of turns, on a strip above the box, with the spinner
  the terminal turns on the left of it. It is the half of `/usage` that fits on
  a phone.
- **The spinner reached the phone as every frame it had ever drawn.** It is one
  line, rewritten many times a second and never ended with a newline, and the
  `\r` rule was applied to finished lines but not to the one still being
  written - so the buffer held the lot, laid end to end. It holds the frame it
  is on, and nothing once it stops.
- **Redaction was silent about itself.** A `.env` value that is also an
  ordinary word - `PROJECT_DIR=aetheris` - is a secret by the only rule
  that never lets a key through, so `!dir` came back full of
  `{{env:PROJECT_DIR}}` with nothing to say why. A `!` command whose output was
  redacted now names what was hidden. README §13a states the three conditions
  outright.

The transcript is a tee on `sys.stdout` rather than a second rendering, which is
why what the phone shows is exactly what the terminal shows, tool boxes and all.

New: `/remote` (with `qr` and `forget`), `remote.py`, `qr.py`,
`tests/test_remote.py`, `tests/test_qr.py`, and `REMOTE_ENABLED`, `REMOTE_HOST`,
`REMOTE_PORT`, `REMOTE_LINES`, `REMOTE_ASK_TIMEOUT`, `REMOTE_PAIR`,
`REMOTE_MAX_BAD_TOKENS`, `REMOTE_LOCKOUT`.

### The board the harnesses share

People run three of these at once in one repository, and until now none of them
knew the others existed: two would read the same file, and the second write
silently threw the first away. The instances in one working tree now share one
locked JSON board - who is here, what they have said, and which files each is
in the middle of changing. A claimed file is refused to the others **by name**,
so the refusal says who to ask.

Three decisions are what keep it from becoming a chat room:

- **A message is 250 characters and must name a path.** Two 4B models given
  room for an essay negotiate the problem instead of solving it. It is a
  physical limit rather than an instruction, for the same reason everything else
  here is.
- **There is no message kind meaning "please do this for me."** That absence is
  the fix for the one thing two small models reliably did to each other: "could
  you test it?" - "yes, could you test it?" - for a whole run, neither ever
  running anything. A question about state can always name a file; a delegation
  never can, so the shape of the message tells the two apart with no guessing at
  intent.
- **A question put to a terminal nobody is sitting at is answered.** A message
  delivered into an idle session is delivered to nothing - the model reads it on
  the next turn, and the next turn is whenever somebody comes back. So the
  channel presses Enter, but only for a direct question, only on an empty
  prompt, and only `CHANNEL_AUTO_TURN_MAX` times between one human line and the
  next. The budget is spent only by turns that came back with *nothing done*, so
  two agents genuinely working can go back and forth all day.

New: `CHANNEL_AUTO_TURN`, `CHANNEL_AUTO_TURN_MAX`, `CHANNEL_MAX_IDLE_REPLIES`
and `CHANNEL_PLAN_NOTE`; `/agents plan`, `/agents clear` and `/agents release`.

### Aetheris

`simple-harness` described the shape of the thing rather than the thing, and it
described it as a stopgap - which it stopped being several releases ago. So:

| Was | Is |
|:---|:---|
| `pip install simple-harness` | `pip install aetheris` |
| `simple-harness` | `aetheris` |
| `python -m simple_harness` | `python -m aetheris` |
| `from simple_harness import ...` | `from aetheris import ...` |
| `~/.localchat/` | `~/.aetheris/` |
| `LOCALCHAT_HOME` | `AETHERIS_HOME` |
| `SIMPLE_HARNESS_ACCEPT_TERMS` | `AETHERIS_ACCEPT_TERMS` |
| `github.com/minjun1177/simple_harness` | `github.com/minjun1177/aetheris` |

### Nobody loses a session to it

A rename is a bad reason to lose a year of conversations, so the state
directory is the one thing that does not move:

- **`~/.localchat` is still the home where it already exists** and
  `~/.aetheris` does not. It is read in place - not copied, not migrated, not
  moved. Upgrading changes nothing on disk, and a person who prefers the new
  name moves the directory themselves, once.
- **`LOCALCHAT_HOME` is still read** when `AETHERIS_HOME` is unset, so a shell
  profile or a CI job that exports the old one keeps pointing where it pointed.
- **`SIMPLE_HARNESS_ACCEPT_TERMS` still counts as agreement**, so an unattended
  job does not start asking a question nobody is there to answer.

Both halves of that fallback are pinned in `tests/test_compat.py`, next to the
surface they are the exception to. The old names are read and never written: a
fresh install only ever sees the new ones.

### The promise stops being provisional

The major version is 1, so the [Compatibility](#compatibility) table is now a
guarantee rather than a record, and the 0.x escape clause that said otherwise is
gone. The state-layout row is the only one the rename touched, and it is the row
that carries the fallback above.

---

## 0.6.0 - 2026-09-08

The release where the harness stopped trusting the model's account of its own
work, in four different places.

### Auto-verify: the project's own check runs itself

A model that edits a file says "done" without running anything - not from
laziness, but because at 4B the thought does not occur, and a system prompt
telling it to check its work is forgotten by the third tool call. So the
harness runs the check instead. After a turn that wrote a file - once per turn,
not once per file - the project's own suite runs and a failure is put back in
front of the model to fix.

The check is found, never invented: a marker file (`pyproject.toml`,
`package.json`, `Cargo.toml`, `go.mod`), an installed runner, and for npm a
`test` script that is not the placeholder `npm init` writes. **What runs is
decided by the extension of what changed**, so a repository holding both
`pyproject.toml` and `package.json` still sends `.py` to pytest and `.ts` to
npm. It gives up rather than nagging: a suite that exceeds `VERIFY_TIMEOUT`
switches itself off, and three failures in a row stop the loop and ask for an
explanation instead of a fourth guess. Python failures come back with
`--showlocals`, so the model is handed the state that caused the failure rather
than only the line it happened on. The same failure arriving twice is counted
as one attempt going nowhere.

`/autoverify on|off`, `VERIFY_TIMEOUT`, `VERIFY_OUTPUT_CHARS`.

### `/tdd`: "make the test pass" cannot mean "edit the test"

`/tdd <request>` locks this project's test files for one request. The lock
lifts itself when the turn ends. Without it, the shortest path from a red test
to a green one runs straight through the assertion.

### Deepthink can start itself over

Stage 6 was the only stage asked to find the work wanting, and it had nowhere
to put what it found: a verify that saw half the plan undone ended the chain
and handed that report back as the answer. Now it says so - `MORE_WORK_NEEDED`,
or its own report read back in one short call - and the six stages run again
**from stage 1**, because what is left after a failed pass is a different piece
of work and planning it is the step that would otherwise be skipped.

Bounded three ways: `DEEPTHINK_MAX_PASSES` (3) is the ceiling, the next pass is
told to finish what the report named and not to widen it, and a pass with
nothing left in it ends after one turn on the existing `NO_PLAN_NEEDED` path.
The two gates lean opposite ways on purpose - unclear means "there is work" when
deciding whether to build, and "it is finished" when deciding whether to go
round again, because a chain that restarts itself on a maybe does not terminate.

### `edit_file` reads what the model meant, and refuses the rest with evidence

An anchor whose spelling can only mean one thing is repaired rather than
rejected. Everything else is refused **with the real lines attached**, so the
next attempt is made against the file instead of against memory. Hashes gained a
third character, the quoted line beats the hash when the two disagree, and a
successful edit hands back the lines around it - so the following edit needs no
re-read.

### A big MCP server is announced, not described

One `@playwright/mcp` server cost 3,549 prompt tokens (4,637 as a native
`tools` field) on every request, in conversations that had nothing to do with a
browser. A server with `MCP_LAZY_MIN_TOOLS` (6) tools or more now sends its name
and its tool names only - 186 tokens - and `use_mcp_server` sends the schemas
when the model asks for them. This is not a permission: calling a tool on a
server that was never described still works, and the call is what loads it.

### An agent that was asked a question is made to answer it

Two 4B instances in one project negotiated over a claimed file correctly right
up to the last step, where the reply was written into the answer - addressed to
the other agent, delivered to nobody - while the other agent sat waiting. The
channel now records who addressed this agent directly, `send_agent_message`
clears it, and a turn that ends with the question outstanding is told so once.
Once, not until it complies: a model that ignores the second reminder ignores
the fourth.

### Also

- README gained a comparison against other harnesses, with the claims that are
  actually enforced marked as such.
- A version already on the index no longer fails the publish workflow, so the
  hand-run `testpypi` → `pypi` → GitHub Release order stops tripping over
  itself.

---

## 0.5.0 - 2026-09-05

- **A stateful Python VM** (`run_python`): a scratch process that keeps its
  variables between calls, with ceilings on memory, output, file size and time,
  and a restart when it dies.
- **Runtime settings** (`/set`): what is settable is *derived* from `config.py`
  rather than listed, so a setting is settable the moment it exists and there is
  no second table to drift. Only the deviations are written to
  `~/.localchat/settings.json`, so an improved default still reaches anyone who
  never overrode it.
- **Prompt caching** for the hosted providers, with a test that fails when
  nothing is being read from the cache - a cache that silently stops working is
  worse than none, because the bill is the only place it shows.
- `/usage` stopped calling two different counts "turns" and now shows the fixed
  per-request cost separately.

## 0.4.2 - 2026-09-03

- **`@path` mentions**: a file, or a directory listing, attached to the message
  by typing `@` - completed from what is actually on disk, and behaving the same
  on Windows.
- **`!command`** at the prompt, and **CLI session resume**.
- CI now catches a tag that disagrees with `aetheris.__version__`, before
  the upload that cannot be taken back.

## 0.3.0 - 2026-09-02

- **Deepthink separated finding faults from fixing them.** A stage allowed to
  fix stops looking as soon as it has something to fix, so the second half of
  its own list went unread. Review is read-only and writes a numbered list;
  revise turns the tools back on and works through it.
- **What this does to the machine is said once, before it does it** (`terms.py`).
- A failed tool result names the call that failed, and long errors are trimmed
  from the middle rather than the end.
- Tool results are trimmed only when the context budget actually needs it.

## 0.2.0 - 2026-09-01

- **`~/.localchat`**: sessions, memory, history and saved keys moved out of
  whatever directory the harness happened to start in. What stays per-project is
  what is genuinely about the project - `.permissions.json`, `.mcp.json`,
  `skills/`.
- **Installable**, Apache-2.0, named Simple Harness, published through Trusted
  Publishing with a dry-run target.
- `--help` and `--version`; the version derives from the package, so there is
  one copy of it.

## Before that

The first tagged release is `v0.2.0`; everything earlier is in the git history.
That history is where the harness got its shape: the tool registry that renders
the prompt and binds dispatch from one table, the JSON repair engine and raw
`<content>` blocks that took local-model session failures from 7/7 to 0/3,
native function calling decided per model rather than per provider, a git commit
per AI edit with `/undo`, sub-agents, MCP without an SDK, and deepthink itself.
