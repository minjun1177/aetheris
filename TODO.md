# TODO
> For ai harness

## list
* [x] Upgrade system prompt
* [x] Enhance file write (almost file_edit?)
* [x] When use url_get, do not return raw html
* [x] Memory
* [x] Get user's input.(Choose from a list of options - multiple questions per call)
* [x] Skills (SKILL.md instruction packs, loaded on demand)
* [x] Session titles (AI-generated or set by hand with /title)
* [x] MCP servers (.mcp.json, stdio/http/sse, tools + resources + prompts)
* [x] Hide <tool_call> when the model talks before calling a tool
* [x] Reasoning models: keep <think> off the screen and out of the history
* [x] Tool permissions (.permissions.json allow/deny, 'a' at the prompt)
* [x] Several tool calls in one turn
* [x] Repair console input that arrives as surrogate escapes (Korean input on a cp949 console)
* [x] Raw <content> blocks so a file body never has to be escaped into JSON
* [x] Repair malformed tool JSON (unclosed brackets, flattened arguments, broken payload)
* [x] Ask the model to resend a tool call we could not parse, instead of ending the turn
* [x] run_cmd: no stdin + timeout, so an interactive program can no longer freeze the app
* [x] Live shell sessions: run_cmd hands the prompt to the model, send_input answers it
* [x] Waiting-for-input detection per platform (/proc on Linux, CPU elsewhere) + tests/test_platform.py
* [x] Decode command output by what it actually is (UTF-8, else the console code page)
* [x] /connect: Anthropic, OpenAI (+compatible), Gemini alongside Ollama
* [x] Pin dependencies to the versions that were actually tested
* [x] Atomic file writes, so a crash cannot empty a session, the memory or the saved API keys
* [x] Token estimate that knows Korean from English, and calibrates against what providers report
* [x] One tool table (toolspec.py): the prompt is rendered from it, dispatch binds through it, drift is a startup error
* [x] Sub-agents: spawn_agent hires a second model for one job and returns only its report
* [x] Answer instead of a blank turn when a reasoning model thinks and says nothing
* [x] Native function calling for Anthropic, OpenAI and Gemini - same tool table, 12KB less prompt
* [x] Native tool calling on Ollama too, decided per model from what the model says it supports
* [x] A git commit per AI edit and /undo to take it back, toggled with /autocommit
* [x] Deepthink: plan -> check -> build -> review the real diff -> verify, driven by the harness
* [x] Stop a model that keeps calling a tool it has just been refused
* [x] Auto-verify: run the project's own check after a turn that wrote a file, and hand a failure back to fix. Three tries, then it has to explain
* [x] Repair an anchor spelling that can only mean one thing; refuse the rest with the real lines attached
* [x] Three-character hashes, and the quoted line beats the hash when they disagree
* [x] An edit hands back the lines around it, so the next one needs no re-read
* [x] pytest runs with --showlocals: a failure arrives as the state that caused it
* [x] /tdd: lock this project's test files for one request, so "make the test pass" cannot mean "edit the test"
* [x] Announce a big MCP server by name instead of describing it; use_mcp_server sends its tools when the model asks
* [x] Remote control: `/remote on` opens one token-locked door into the running session - the transcript, the prompt, and the approvals, on a phone
* [x] Ollama: keep the model loaded (OLLAMA_KEEP_ALIVE), and temperature / seed when they are set
* [x] Retry 429 / 5xx / a dropped connection with backoff, never once the reply has started
* [x] move_file: git mv for a tracked file, one commit, one /undo
* [x] Ring the terminal bell when a long turn ends (TURN_BELL_SECONDS)
* [x] Headless: aetheris -p "..." with piped input, --auto-allow and --json
* [x] bench/run.py: the README tasks N times, graded, saved, --compare
* [x] search_in_file: .gitignore, binaries skipped, glob, context lines, ripgrep when present
* [x] find_files(pattern): glob over the project, .gitignore honoured, up to 200
* [x] Loop guard: the same call 3 times is warned, the 4th refused; a write in between resets it
* [x] update_todos: a checklist kept with the session, its open items shown before every request
* [x] The nine on/off commands are /set switches; the old names still answer, for the session
* [x] /help shows the six common commands; /help all shows every one
* [x] README: a 150-line front page; the rest in docs/, one file per subject
* [x] Classifiers: 3.14, and Linux/macOS/Windows instead of OS Independent
* [x] .github/check_dist.py: wheel, sdist and classifiers checked in CI; the sdist runs the suite
* [x] py.typed, and a library: MCPServer, start_shell in aetheris.__all__
* [x] /rewind: the conversation before the last prompt, and that prompt back in the box
* [x] /btw: a side question answered from the conversation and not kept
* [x] /copy: an answer or a code block of it, without the frame, to the clipboard or a file
* [x] /context: a window per model - the model's own where it reports one, or set by hand
* [x] /effort: reasoning effort per provider (Anthropic, OpenAI, Gemini, Ollama think)
* [x] read_file start_line/end_line; a long file is cut between lines, not inside one
* [x] Independent read-only calls may share a reply
* [x] Deepthink stage 1 names all six stages
* [x] Ctrl+O: the last turn uncut
* [x] /update and a once-a-day check against PyPI
* [x] Whole-project Tree-sitter index (symbol table): find_symbol, definitions and references
* [x] /btw f keeps the aside in the conversation; the aside is saved at once
* [x] /sessions delete and /sessions rename
* [x] /loop, /schedule and /tasks: prompts sent on an interval or at a time, while the session is open
* [x] run_cmd background: a job id at once, and the model told when it ends (read_background)
* [x] spawn_agent: provider:model and SUBAGENT_MODELS, and isolation="worktree"
* [x] /init writes the instructions file; /add-dir widens the project for the session

## next

* [ ] Split a part out to its own PyPI package only when someone asks for it - `mcp_client` first (the library in `aetheris.__all__` comes before any split)

## from the 1.4 reviews (P2, not blocking)

Left open on purpose after the pre-release fixes; each names where to start.

Tools, permissions, checkpoints
* [ ] `checkpoint.seal` reads a whole file to hash it: stream the hash, as `save` caps at 10 MB
* [ ] A dropped-hunk note points one line above the change (`tools.py`, `group[0][1] + 1`)
* [ ] `multi_edit` draws a diff but offers no hunk choice (`h`), unlike `edit_file`; the docs say it does
* [ ] `/sessions <word>` parses every session file per query, on the UI thread
* [ ] After Ctrl+C in a streaming reply, a line queued meanwhile is printed right behind the progress row (`TPS: 10.2❯ second`)

Sandbox and git
* [ ] `sandbox.local_sockets()` walks `/run` and globs the home on every wrapped command; cache with a short TTL
* [ ] Only `TMPDIR` (or `TEMP` on Windows) is pointed at the sandbox's temp dir; set `TMP`/`TEMP` too
* [ ] SBPL string escaping handles `\` and `"` only; a newline in a path breaks the profile (fails closed)
* [ ] The "may be the sandbox" hint fires on everyday errors and disappears when there is no output
* [ ] Windows: `available()` is always true; `/doctor` does not try a real run
* [ ] Windows: `CreateProcessAsUserW` without a restricted token may fail for non-admins (unverified)
* [ ] Windows: job handles leak on failure paths; `icacls` failures are recorded as success; label store is not atomic; `/T` without `/L` may follow junctions
* [ ] Windows: `sandbox.release()` at start-up reverts labels another running instance set
* [ ] Linux: with a `.git` that is a symlink every sandboxed command fails (`Can't mount on symlink destination`); it fails closed, but does not say why
* [ ] `git_ops.repo_root` caches "" after a refusal, so autocommit and `/undo` stay off for the session even once the cause is gone

Hooks, plugins, agents
* [ ] Two unrelated plugins of one name in folders side by side are shown as an update of each other (`plugins.before`); both are still asked about
* [ ] Aetheris-format hooks use `shell=True`; a timeout kills the shell, not its children (Claude-format hooks kill the group)
* [ ] `"shell": "bash"` is ignored on POSIX; the hook runs under `/bin/sh`
* [x] Matchers follow Claude Code's rule: plain names an exact list (`|` or `,`), anything else an unanchored regex
* [ ] Stop hooks run `STOP_LIMIT + 1` times
* [ ] A Stop hook's block reason is saved as a `role: "user"` message, and shows in `/copy` and `/export`
* [ ] worktree isolation uses a process-wide `os.chdir`; other threads see the worktree, and `remove --force` can race them
* [ ] In a worktree, project agent files resolve to another real path and drop out of trust silently

MCP and OAuth
* [ ] Refresh: the expiry check is outside the lock (a single-use refresh token makes the second caller ask to log in again), and the network call holds the global lock
* [ ] `mcp-oauth.json` has a thread lock only; two processes overwrite each other's logins
* [ ] A malformed authorization server reply raises `ValueError`/`AttributeError`, not `OAuthError`
* [ ] `canonical()` and `_origin()` (mcp_oauth, mcp_client) do not drop default ports, so `https://h:443` is another origin than `https://h`
* [ ] OAuth discovery no longer follows redirects or another origin's metadata: say which URL refused and why, so a server that moved its `.well-known` is diagnosable
* [ ] The `sse` transport never sends the stored OAuth token
* [ ] A refresh that fails mid-session with 401 does not mark the server as needing login in `/mcp`

TUI, prompt, clipboard
* [ ] Right-click paste and drag-copy run clipboard tools on the prompt's event loop (up to 20 s on WSL)
* [ ] Ctrl+V images pile up in `~/.aetheris/clipboard` with no cleanup
* [ ] Long pasted text is kept for the life of the process
* [ ] WSL: no `powershell.exe` fallback for clipboard images (`screen._readers()` has one)
* [ ] The status line `stat`s `~/.claude/settings.json` every second on redraw
* [ ] TPS counts progress chunks, so it reads high
* [ ] `toolspin` rescans the accumulated JSON on every fragment

Settings and other
* [ ] `vault.own()` re-reads the token file per tool result; a non-numeric `SECRET_MIN_LENGTH` in `config.py` raises

## from the 1.5 pre-release review (P2, not blocking)

Found by the review of `v1.4.0..HEAD`; the P1s and the serious P2s were fixed
before the release. Each names where to start.

Sub-agents and the loop
* [ ] A background sub-agent's writes land in the global `verify._pending`, so the main turn runs the project's check against a half-written tree (`verify.note_written`, no per-agent scope)
* [ ] `_ask_even_in_auto` saves and restores the global `AUTO_ALLOW` outside `_ASKING`; two side-by-side agents asking at once can leave auto mode off for the session (fails closed)
* [ ] Ctrl+C during side-by-side agents returns the prompt while their threads finish the request in flight (its tool calls are not made)
* [ ] `end_process` on a background sub-agent says "Stopped" at once while its request in flight runs on; its report is never delivered (`background.stop` sets `reported`)
* [ ] Sub-agents can overwrite the conversation's todo list (`update_todos` is not in `subagent.DENIED`)
* [ ] `tools._spill` keeps every trimmed output (up to 20 MB each) in the scratch dir until exit, with no count or size cap
* [ ] `_unmention` turns `write_file("@x")` into a write to an existing `x` when `@x` does not exist; keep it for reads and for files the prompt @-mentioned, not for new paths
* [ ] `_keep_mixed_endings` drops a lone `\r` inside a mixed-ending file

TUI
* [ ] The sidebar re-estimates the whole conversation's tokens on every render and twice a second, inside `screen.ledger.lock` (~80 ms at 100k tokens); cache by message count
* [ ] A kept listing is replayed at the width it was printed (`_show_aside`), not the terminal's new one
* [ ] `transcript.aside()` can cut an escape sequence in half when it truncates
* [ ] Esc or Ctrl+C during a turn leaves the queued line, which is then sent as a new turn a second later
* [ ] A queued line taken by `_maybe_task_turn` can be lost if `exit()` raises or another wait wins `asyncio.wait`
* [ ] Lines typed mid-turn skip UserPromptSubmit hooks, `@` mention expansion and custom `/command` expansion
* [ ] `sidebar.note_changed` removes from `CHANGED` without a lock; two sub-agents writing one file can raise after the write
* [ ] `_paged_output` redirects the process's stdout around a slash command, so a background thread's print during `/doctor` lands in the viewer

Claude Code compatibility and MCP
* [ ] `claudesetup.forget_gone` drops every saved answer (a "no" too) for skills in a folder that was briefly unreadable (`skills.scan` returns `[]`)
* [ ] A skill name containing `@` confuses the `name@digest@path` key parsing
* [ ] Skill digests walk every file (`node_modules` included) four or five times at start-up
* [ ] A late ping or error from a cancelled MCP attempt is answered on the next attempt's transport
* [ ] `start_new_session=True` for stdio servers: a hang-up no longer reaches them, and `close()` leaves an `npx`-wrapped server's grandchildren

Rewind, CLI
* [ ] `--disallowedTools Bash` does not cover `run_python`, nor `WebFetch` cover `call_api`, nor `Write` cover `create_dir` (documented for `run_python` only); consider grouping them

Bench and release
* [ ] `publish.yml`: the pypi job runs from any ref on `workflow_dispatch`, and `check_version.py` passes when there is no tag; add `if: github.ref_type == 'tag'`
* [ ] `ci.yml` and `ollama.yml` have no `permissions:` block; add `contents: read`
* [ ] `bench/polyglot.py`: the work dir and home leak if anything raises before the cleanup
* [ ] Publish a full polyglot run with the 20-turn budget (the last one stopped at 17 of 34)

From the audit of 2026-12-23
* [x] An `@name` in the output of a background command that ended no longer pulls that file in
* [x] `REMOTE_HOST` set by hand to an address others can reach asks for the pairing code
* [x] Checkpoints are told apart by a number of the session's own, not by process id
* [x] A new file follows the umask
* [ ] With `SANDBOX` on, `git_ops.refusal` starts one more git for each git call (1.4 ms on one machine, 47 on another). Left on purpose: a kept answer and a check without git were both tried on 2026-12-24, and each let a sandboxed command out (`tests/test_sandbox.py`, "What git says can be bent")
* [x] A sandboxed command still running could change the repository between `git_ops.refusal` and git itself; git is tied to the one that was looked at
* [x] A sandboxed command still running could write `.git/config` once git outside had replaced it; the whole of `.git` is read-only in there
* [x] Windows: a sandboxed command could rename `.git` and put another in its place, whose programs your own git then ran outside the sandbox (tried on 2026-12-28); it is held open, so it stays where it is
* [x] macOS, and Linux with `/add-dir` around the project: a sandboxed command could move the project's folder as a whole, `.git` with it (found by macOS CI on 2026-12-28)
* [x] `/remote on lan` with a door already open on loopback moves it to the network, behind a new link, and says so
* [x] A socket that goes away just before bwrap mounts over it no longer makes the sandboxed command fail

From the push reviews of the 1.5 fixes
* [ ] `permissions._whole_server` compares without `_normalise`, so `mcp__GitHub` misses on macOS and Windows, where rules fold case
* [ ] `git_ops.ai_commits_since` compares in whole seconds: a commit made earlier in the point's own second counts as after it
* [ ] Mid-turn, a queued command holds back the plain lines after it too (`tui.take_steered(commands=False)`); intended for order, but the docstring should say so
* [ ] `tests/test_docs.py` treats every `*.md` name in the docs as a file that must exist; allow the names of files that belong to other tools, such as Claude Code's instructions files
* [ ] `tests/test_sidebar.py` skips the deleted-folder check on Windows; patch `os.getcwd` to raise instead, so every platform runs it
