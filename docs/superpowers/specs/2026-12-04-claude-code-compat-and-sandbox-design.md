# Claude Code compatibility, sandbox and terminal extras - design

Date: 2026-12-04
Status: draft, awaiting approval

## Intent

Let the subagent definitions and plugins people already have for Claude Code
work in Aetheris unchanged, and close the gaps against Claude Code and
Antigravity that matter in daily use: richer hooks, an OS sandbox that keeps a
failing test or a wrong command from touching the system, clipboard images,
vim input, a scriptable status line and `/doctor`.

The driver is reuse: the user runs Claude Code with six plugins (superpowers,
ponytail, claude-mem, cloudflare, rust-analyzer-lsp, you-should-know) and wants
the same skills, commands, agents and hooks available in Aetheris without a
second copy.

## Goals

- Claude Code hook config (`settings.json` `hooks`), agent files
  (`.claude/agents/*.md`) and installed plugins load in Aetheris as-is.
- A command the model runs cannot write outside the project or reach the
  network unless the user approves it, on Linux, macOS and Windows.
- Every existing Aetheris config keeps working: `.hooks.json`,
  `.permissions.json`, `.aetheris/commands`, `skills/`, `.mcp.json`.

## Non-goals

- Renaming Aetheris's tools. The model keeps `run_cmd`, `edit_file`, etc.
- Installing or updating plugins from a marketplace (plugin option 2) - last
  in the queue, designed separately when reached.
- LSP, IDE integration, output styles.
- Sandboxing the user's own commands: hooks, `!` lines, MCP servers.

## Anti-goals (failure even if it "works")

- A cloned repository runs a command on this machine without being asked
  first (hooks, agents or plugin hooks from a project directory).
- The sandbox is on, its tool is missing, and commands run unsandboxed
  anyway (it must fail closed).
- Prompts tuned for small local models change because of this work.

## Order of work

Each item is its own commit, tests included:

1. Vim input mode
2. Clipboard image paste
3. `/doctor`
4. Status line
5. Hooks (Claude Code compatible)
6. Custom subagents (Claude Code compatible)
7. Plugins: read Claude Code's installed plugins, then `/plugin add <dir>`
8. Sandbox: Linux, macOS, Windows
9. (later, separate design) Plugins: Aetheris's own install

## Approaches considered

### Tool names (decided: A)

- **A. Translate at the boundary** (chosen). Internal names stay; one table
  maps Claude Code names to Aetheris tools and argument names, used only when
  reading Claude Code files and when building hook payloads.
- B. Rename the tools to Claude Code's names with the old names as aliases.
  Rejected: only ~19 of 48 tools have a counterpart, argument shapes differ
  anyway (`edit_file` is not `Edit`), and every prompt, test and doc would
  move.

### Plugin source (decided: 1 + 3 now, 2 last)

- **1. Read what Claude Code installed** (chosen, first).
- **3. Register a local plugin directory** (chosen, second).
- 2. Aetheris installs from git/marketplaces itself (last, separate design).

### Windows sandbox (decided: A)

- **A. Low-integrity token** (chosen). Run commands at low integrity; label
  the project and a scratch dir low-integrity so they stay writable. Reads
  work everywhere, so Python/git/node from AppData run. Cannot block the
  network without admin rights - documented, shown in `/doctor`.
- B. AppContainer. Blocks network too, but cannot read AppData-installed
  tools without granting read ACLs path by path; far more Win32 code.
- C. Run in WSL. Breaks Windows-native projects.

## Shared piece: `aetheris/claudecompat.py`

One module owns the Claude Code vocabulary:

```
TOOLS = {   # Claude Code name -> (Aetheris tool, {cc_arg: aetheris_arg})
  "Bash":         ("run_cmd",          {"command": "command", "run_in_background": "background"}),
  "BashOutput":   ("read_background",  {"bash_id": "job"}),
  "KillShell":    ("end_process",      {"shell_id": "session"}),
  "Read":         ("read_file",        {"file_path": "filepath", "offset": "start_line", "limit": "limit"}),
  "Write":        ("write_file",       {"file_path": "filepath", "content": "content"}),
  "Edit":         ("edit_file",        {"file_path": "filepath", "old_string": "old_content", "new_string": "new_content"}),
  "MultiEdit":    ("multi_edit",       {"edits": "edits"}),
  "Glob":         ("find_files",       {"pattern": "pattern"}),
  "Grep":         ("search_in_file",   {"pattern": "query", "glob": "glob"}),
  "LS":           ("list_dir",         {"path": "dirpath"}),
  "WebFetch":     ("get_url",          {"url": "url"}),
  "WebSearch":    ("search_web",       {"query": "query"}),
  "NotebookEdit": ("edit_notebook",    {"notebook_path": "filepath", "new_source": "content"}),
  "TodoWrite":    ("update_todos",     {"todos": "todos"}),
  "Task":         ("spawn_agent",      {"prompt": "task", "subagent_type": "agent"}),
  "Agent":        ("spawn_agent",      {"prompt": "task", "subagent_type": "agent"}),
  "AskUserQuestion": ("get_user_input", {"questions": "questions"}),
  "Skill":        ("use_skill",        {"skill": "skill_name"}),
  "ExitPlanMode": ("submit_plan_for_approval", {}),
}
```

Functions: `to_aetheris(cc_name)`, `to_claude(aetheris_name)`,
`input_for_hook(tool, args)` (translated fields + every original argument
under its own name, so nothing is lost), `input_from_hook(tool, updated)`
(translates back only known fields; unknown keys are ignored; a `Grep`
`pattern` sets `is_regex: true`, since Claude Code's is a regex), and
`matcher_matches(matcher, tool)` for Claude Code's regex matchers
(`"Edit|Write"`, `"mcp__.*"`, `""`/`"*"` = all), tried against both the
Claude Code name and the Aetheris name. `mcp__server__tool` names are the same
in both.

Permission rules additionally accept Claude Code names: `Bash(git push*)` is
read as `run_cmd(git push*)`.

## 1. Vim input mode

`/set VIM_MODE on` (default off, saved like other settings). Passes
`vi_mode=True` to the `PromptSession`; the bottom toolbar shows `-- INSERT --`
/ `-- NORMAL --`. Existing bindings (Shift+Tab mode cycle, Ctrl+O, paste
handling, `@`/`/` menus) must still work in insert mode; tested with
prompt_toolkit's pipe input.

## 2. Clipboard image paste

Ctrl+V at the prompt (Alt+V on Windows Terminal, where Ctrl+V is the
terminal's own paste) reads an image from the system clipboard:

| OS | Reader |
| --- | --- |
| Windows | PowerShell `Get-Clipboard -Format Image` saved as PNG |
| macOS | `osascript` (`«class PNGf»`), `pngpaste` if present |
| Linux Wayland | `wl-paste --type image/png` |
| Linux X11 | `xclip -selection clipboard -t image/png -o` |

The PNG is written to the session's scratch dir and goes through the existing
`images.want()` path, shown in the box as `[Image #1]` like a paste label.
No image in the clipboard → the key falls through to normal text paste. Over
SSH with no display there is no clipboard: the key says so once
(`nothing here can reach the clipboard`, the wording `/copy` already uses).

## 3. `/doctor`

One screen, each line OK / WARN / FAIL with the fix:

- Python version, install method, Aetheris version vs PyPI (existing
  `update` check, no new request if checked today)
- Active provider and model reachable (one cheap request, with timeout)
- Settings, `.permissions.json`, hooks, `.mcp.json`, plugin and agent files:
  parse errors (each module already collects `errors`)
- Untrusted project configs waiting for a decision
- MCP servers started / failed
- External tools: git, rg, and the sandbox tool for this OS (bwrap,
  sandbox-exec, Windows low-integrity support); Windows line states the
  network is not blocked
- Clipboard reader available
- Terminal: TTY, colours, width

Read-only; never changes anything.

## 4. Status line

Claude Code's format, in `~/.aetheris/settings.json` or a Claude Code
`settings.json`:

```json
{"statusLine": {"type": "command", "command": "~/.aetheris/statusline.sh", "padding": 0}}
```

The command gets a JSON object on stdin (`session_id`, `cwd`,
`model.id`/`display_name`, `workspace.current_dir`/`project_dir`,
`cost.total_cost_usd` where known, `context` tokens used/window, Aetheris's
`mode`) and its first stdout line is drawn above the existing mode line.
Run at most every 300 ms, after a turn and on mode/model change, timeout 2 s;
a failing command shows nothing and is reported once and in `/doctor`.
Project-level `statusLine` is a command from the repository, so it needs trust.

## 5. Hooks

### Files, in run order

1. `~/.aetheris/hooks.json` (Aetheris format, unchanged)
2. `~/.claude/settings.json` `hooks` (user; only when `CLAUDE_COMPAT` is on,
   default on)
3. Enabled plugins' `hooks/hooks.json` (section 7; per-plugin trust)
4. `.hooks.json` (project; trust)
5. `.claude/settings.json`, `.claude/settings.local.json` `hooks` (project;
   trust)

### Events

| Claude Code event | Fires | Can block |
| --- | --- | --- |
| `PreToolUse` (= `pre_tool`) | before a tool call, after permission rules | yes |
| `PostToolUse` (= `post_tool`) | after a tool call | feedback only |
| `UserPromptSubmit` | before a typed prompt is sent | yes (prompt dropped, reason shown) |
| `Stop` (= `turn_end`) | turn ends | yes (`decision: block` → model continues with the reason, max 3 times in a row) |
| `SubagentStop` | `spawn_agent` finishes | yes (agent continues) |
| `SessionStart` | start, `/clear`, after compaction, resume (`source`: startup/clear/compact/resume) | no |
| `SessionEnd` | exit, `/clear` (`reason`) | no |
| `PreCompact` | before auto or `/compact` (`trigger`) | no |
| `Notification` | an approval prompt or question waits for the user, or a turn ends after `TURN_BELL_SECONDS` | no |

### Input (stdin)

Claude Code's shape: `session_id`, `transcript_path` (the saved session file),
`cwd`, `hook_event_name`, plus per event `tool_name` (Claude Code name when
one exists, else the Aetheris name), `tool_input` (via `input_for_hook`),
`tool_response`, `prompt`, `source`, `reason`, `trigger`, `message`. Aetheris
format hooks keep receiving their current payload and `AETHERIS_*` variables;
both get `CLAUDE_PROJECT_DIR`, and plugin hooks get `CLAUDE_PLUGIN_ROOT`.

### Output

- Exit 0: success. stdout is parsed as JSON if it is JSON; for
  `UserPromptSubmit` and `SessionStart` plain stdout is added as context.
- Exit 2: block; stderr is the reason given to the model (PreToolUse,
  UserPromptSubmit, Stop, SubagentStop) or shown to the user.
- Other non-zero: non-blocking error, shown to the user. (The Aetheris format
  keeps "any non-zero refuses" for `pre_tool`, as today.)
- JSON fields honoured: `continue: false` + `stopReason` (end the turn),
  `suppressOutput`, `systemMessage` (shown to the user), `decision`/`reason`,
  `hookSpecificOutput.permissionDecision` = allow | deny | ask
  (+ `permissionDecisionReason`), `hookSpecificOutput.updatedInput`,
  `hookSpecificOutput.additionalContext` (UserPromptSubmit, SessionStart,
  PostToolUse).
- `permissionDecision: allow` skips the approval prompt but never a `deny`
  rule.
- Hook entries with `"type": "prompt"` or other non-command types are
  reported as unsupported in `/hooks` and `/doctor` and skipped.
- Matchers with `"async": true` run without waiting; output ignored.

## 6. Custom subagents

### Files (higher wins on a name clash)

`.aetheris/agents/*.md`, `.claude/agents/*.md` (project; trust per file set),
`~/.aetheris/agents/*.md`, `~/.claude/agents/*.md`, enabled plugins'
`agents/*.md`.

### Format (Claude Code's)

```markdown
---
name: code-reviewer
description: Reviews a diff for bugs. Use after a change.
tools: Read, Grep, Glob, Bash      # optional; omitted = all the parent has
model: sonnet                      # optional: inherit | sonnet | opus | haiku | provider:model
---
System prompt for the agent.
```

- `tools:` names go through `to_aetheris`; unknown names are reported and
  dropped; `mcp__*` names kept. `DENIED` still applies.
- `model:` `inherit`/absent → current model. `sonnet`/`opus`/`haiku` → the
  newest Anthropic model of that family when an Anthropic provider is
  configured, else current model with a one-line note. `provider:model` used
  as given.
- `spawn_agent` gains an `agent` parameter (the name). The system prompt lists
  available agents by name and description, the way the skills catalogue does.
- The body is prepended to the existing subagent prompt; the brief is
  unchanged.
- `/agents` keeps its current meaning (the channel); defined agents are listed
  by `/agents defined`. (Builder's call if a better name exists.)

## 7. Plugins

### Source 1: Claude Code's installed plugins

Read `~/.claude/plugins/installed_plugins.json` (version 2) and
`enabledPlugins` from `~/.claude/settings.json` (and the project's
`.claude/settings.json`). An entry applies if enabled and its scope is `user`,
or `project` with `projectPath` equal to the current project. Use its
`installPath`. Read-only: Aetheris never writes Claude Code's files.

### Source 3: local directories

`/plugin add <dir>` records the absolute path in
`~/.aetheris/plugins.json`; `/plugin remove <name>`; `/plugin` lists every
plugin with source, version, what it contributes, on/off.

### What a plugin contributes

From `.claude-plugin/plugin.json` (or `plugin.json`) and the conventional
dirs: `skills/` → skill dirs, `commands/` → command dirs (namespaced
`/plugin:command` when the name clashes), `agents/` → agent files,
`hooks/hooks.json` → hooks, `.mcp.json` → MCP servers. `${CLAUDE_PLUGIN_ROOT}`
is expanded in hook commands and MCP configs. Each discovery function
(`skills.skill_dirs`, `commands.directories`, `mcp_client.config_paths`,
`hooks.config_paths`, agent dirs) appends plugin entries after its own.

### Trust

The first time a plugin is seen (or its version changes), Aetheris asks once:
enable this plugin in Aetheris? Shows what it contributes, hooks first. The
answer is kept by the existing `trust` store, keyed by plugin name + version.
`/plugin enable|disable <name>` changes it later. Disabled in Claude Code →
never loaded.

## 8. Sandbox

### Behaviour (all OSes)

- `SANDBOX` setting: `off` | `on` (default `off` in this release; `/set
  SANDBOX on`; `/doctor` recommends it). Applies to `run_cmd` (foreground and
  background), `run_python`, and auto-verify checks.
- Reads: allowed everywhere. Writes: the project root (and `/add-dir` dirs),
  a per-session scratch dir, and the OS temp dir mapped to that scratch dir.
  Everything else read-only.
- Network: blocked (Linux, macOS). Windows: not blocked (stated).
- `run_cmd` gains `sandbox: false`. A call with it always asks for approval,
  even in auto mode and with an allow rule, and the prompt says it runs
  outside the sandbox. A command that fails with a sandbox-looking error
  (EROFS/EACCES on a path outside the project, network unreachable) gets a
  hint in its result that it may need `sandbox: false`.
- Tool missing while `SANDBOX` is on → the call is refused with the install
  hint. Never runs unsandboxed.

### Linux: bubblewrap

```
bwrap --ro-bind / / --dev /dev --proc /proc
      --bind <project> <project> [--bind <added dir> ...]
      --bind <scratch> /tmp
      --unshare-net --unshare-pid --die-with-parent --new-session
      -- /bin/sh -c <command>
```

`--new-session` is dropped for interactive `run_cmd` sessions that need a
controlling terminal only if tests show it breaks `send_input`.

### macOS: sandbox-exec

Generated SBPL profile: `(allow default)`, `(deny file-write*)`, then
`(allow file-write* (subpath "<project>") (subpath "<scratch>")
(literal "/dev/null") (subpath "/dev/fd"))`, `(deny network*)` except
`(allow network* (local unix))`. Run as `sandbox-exec -p <profile> /bin/sh -c
<command>`.

### Windows: low-integrity token

Via ctypes: duplicate the current token, set its integrity level to Low
(`S-1-16-4096`), `CreateProcessAsUser`. Before first use in a session, label
the project dir and scratch dir with a low mandatory label (inheritable,
`(OI)(CI)` no-write-up), remembering the previous label so `/set SANDBOX off`
and exit restore it. TEMP/TMP point at the scratch dir. Job object with
kill-on-close so the tree dies with the session.

### Testing

Linux: real bwrap tests here and in CI (write outside project fails, inside
succeeds, network fails, `sandbox: false` asks). macOS and Windows: the same
tests, run in the existing CI matrix jobs; skipped where the tool is absent,
with a test that the absence refuses rather than runs.

## Constraints

- No new runtime dependencies. Python 3.10-3.14; Linux, macOS, Windows CI
  must stay green.
- Small-model prompts unchanged except: the agents catalogue line (only when
  agents exist) and `sandbox` parameter on `run_cmd`.
- Pre-existing failures in `tests/test_durability.py` and
  `tests/test_images.py` are not this work's to fix (they read the real
  home); new tests must isolate `AETHERIS_HOME`.

## Left to the builder

- Exact file/function names beyond `claudecompat.py`.
- Status line refresh mechanics within the stated limits.
- `/doctor` line wording and order.
- Whether Windows label restore needs a crash-recovery record (recommended:
  write the previous labels to the scratch dir's parent and restore on next
  start).
