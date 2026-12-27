# Hooks

[← README](../README.md)

**Hooks** are your own commands, run at three points: before a tool call,
after one, and when a turn ends. Permission rules can only say *yes*, *no* or
*ask*. A hook can look at the call with a program you choose: it can refuse a
`git push` that fails a check, format a file as soon as it is written, or show a
desktop notification when a long turn finishes.

---

## Where they live

| File | Used |
| :--- | :--- |
| `~/.aetheris/hooks.json` | Always. These are your own commands |
| `.hooks.json` in the working directory | **Only once trusted.** A command in it runs on your machine as you, so it is shown and asked about the way a project's `.mcp.json` is. The answer is kept against the file's sha256, so a changed file is asked about again |

Hooks from both files run, user hooks first. `/hooks` lists them, and
`/hooks reload` reads both files again. `/set HOOKS_ENABLED off` stops all of
them.

---

## The file

```json
{
  "pre_tool": [
    {"match": "run_cmd(git push*)", "command": "./scripts/check-push"}
  ],
  "post_tool": [
    {"match": "edit_file", "command": "ruff format \"$AETHERIS_FILES\""},
    {"match": "write_file(*.py)", "command": "ruff check \"$AETHERIS_FILES\""}
  ],
  "turn_end": [
    {"command": "notify-send aetheris \"turn finished\""}
  ]
}
```

| Event | When | A non-zero exit |
| :--- | :--- | :--- |
| `pre_tool` | After the permission rules, before the approval prompt and the tool | **Refuses the call.** The model gets a `[System]` result with what the hook printed |
| `post_tool` | After the tool ran | Cannot take the call back, so what the hook printed is **added to the result** as `[Hook] ...` |
| `turn_end` | When a turn ends, finished, stopped or failed | Printed on screen, never sent to the model |

`match` is a permission rule, either `tool` or `tool(pattern)`, matched as a
**deny** is: by any file the call names, however its path is spelled, and on a
tool that writes, for every tool that writes. If it is left out, the hook applies to every tool. `turn_end` ignores it.

---

## What a hook is given

On **stdin**, one JSON object:

```json
{"event": "pre_tool", "tool": "write_file",
 "arguments": {"filepath": "src/app.py", "content": "..."},
 "files": ["src/app.py"], "cwd": "/home/me/project"}
```

`post_tool` also carries `result`, and `turn_end` carries `outcome`
(`done`, `stopped` or `error`).

| Variable | Holds |
| :--- | :--- |
| `$AETHERIS_EVENT` | `pre_tool`, `post_tool` or `turn_end` |
| `$AETHERIS_TOOL` | The tool's name; empty for `turn_end` |
| `$AETHERIS_FILES` | The files the call names, one per line |

**Important:** the hook's environment has no provider API keys in it, the same
as `run_cmd`'s. Arguments are passed as the model wrote them, so a
`{{env:NAME}}` placeholder arrives as the placeholder, not as the secret, and
`post_tool`'s `result` is redacted exactly as the model's copy is.

A hook that runs longer than `HOOK_TIMEOUT` seconds (30 by default) counts as
failed. At most `HOOK_OUTPUT_CHARS` characters of its output are kept.

---

## Claude Code hooks

A file with a top-level `"hooks"` object is read in **Claude Code's format**, so
hooks written for Claude Code work unchanged. The Aetheris format above keeps
working as it is.

```json
{"hooks": {"PreToolUse": [
  {"matcher": "Bash|Edit", "hooks": [
    {"type": "command", "command": "./check.sh", "timeout": 60}]}]}}
```

| File | Used when | Trust |
| :--- | :--- | :--- |
| `~/.claude/settings.json` | `CLAUDE_COMPAT` is on (the default) | none, it is yours |
| `.claude/settings.json`, `.claude/settings.local.json` | the project has them | asked once, like `.hooks.json` |
| a plugin's `hooks/hooks.json` | the plugin is trusted | per plugin |

Run order: `~/.aetheris/hooks.json`, `~/.claude/settings.json`, `.hooks.json`,
`.claude/settings.json`, `.claude/settings.local.json`, then plugins. A project
file that is not trusted runs nothing, and a `.claude/settings.json` with no
`hooks` in it is not a trust question at all.

### Events

| Event | Fires | Can block |
| :--- | :--- | :--- |
| `PreToolUse` | before a call, after the permission rules | yes |
| `PostToolUse` | after a call that worked | its reason is added to the result |
| `PostToolUseFailure` | after a call that failed, with its `error` (`is_interrupt` false) | its reason and context are added to the result |
| `PermissionRequest` | an approval question is about to be asked - in the background and under `-p` too | `decision` `{"behavior": "allow"}` runs it unasked; `"deny"` refuses it with `message`, and `interrupt: true` ends the turn. Exit 2 is not a decision here |
| `UserPromptSubmit` | before a typed prompt is sent | yes, the prompt is dropped |
| `Stop` | the turn ends | yes, the model goes on with the reason (3 times in a row at most) |
| `SubagentStart` | a `spawn_agent` starts (`agent_id`, `agent_type`) | no; its `additionalContext` goes into the sub-agent's brief |
| `SubagentStop` | a `spawn_agent` finishes | yes, same limit |
| `SessionStart` | start, `/clear`, after compaction (`source`: startup, resume, clear, compact) | no |
| `SessionEnd` | exit, `/clear` (`reason`) | no |
| `PreCompact` | before auto or `/compact` (`trigger`: auto, manual) | no |
| `Notification` | an approval or question waits | no |

`matcher` is tried against Claude Code's tool name (`Bash`, `Edit`,
`Write`, `Agent`, `mcp__server__tool`), an older name it still accepts (`Task`,
`KillShell`) and Aetheris's (`run_cmd`); empty or `*` matches every call. As in
Claude Code, a matcher of names alone - letters, digits, `_`, `-`, spaces, `,`
and `|` - is an exact list (`Edit|Write`, `Edit, Write`), so `Edit` does not
match `NotebookEdit`; any other character makes it a regular expression matched
anywhere in the name (`^mcp__memory`, `Edit.*`). Three tools here that write
files answer to Claude Code's names for it as well, so that a guard on
`Edit|Write` sees them: `multi_edit` to `Edit`, `copy_file` and `move_file` to
`Write`, each with the file written as `file_path`. A `multi_edit` of several
files asks the hook once for each, and one "no" stops the call. For
`SessionStart` it is tried against `source`, for `PreCompact` against `trigger`,
for `SessionEnd` against `reason` and for `SubagentStart` against `agent_type`. The other events have nothing to match:
leave their `matcher` empty, or the hook does not run.

A decision is the JSON object a hook prints. Text around it - a shell profile's
banner, a line of the hook's own - does not hide it.

### How the command runs

| Entry | Runs as |
| :--- | :--- |
| `command` and `args` (exec form) | `command` started directly with `args` as its arguments, no shell; `${CLAUDE_PLUGIN_ROOT}` and `${CLAUDE_PROJECT_DIR}` are filled in as text |
| `command` alone (shell form), **macOS / Linux** | `sh -c` |
| `command` alone, **Windows** | Git Bash; PowerShell (`pwsh` first, then Windows PowerShell) when the entry says `"shell": "powershell"`, or when there is no Git Bash - which is then said once (placeholders become `${env:NAME}`) |

This is how Claude Code runs them. A hook's `args` used to be dropped, so the
program ran alone - `python3` with no arguments, which on Windows is the
Microsoft Store's stand-in and opened the Store at every start and `/clear`.

The hooks of one event run at the same time, as in Claude Code, so a tool
call waits for the slowest of them rather than for all of them in turn.
What they say is read in the order they are configured. Every one of them
runs even when another blocks: do not count on one hook's block to keep
another from running.

### Input and output

stdin is Claude Code's JSON: `session_id` (one id for the whole conversation,
from its first hook on, kept across `--resume` and a new title; `/clear` and
`/fork` start a new one), `transcript_path`, `cwd`,
`hook_event_name`, and per event `tool_name`, `tool_input` (Claude's field names
beside Aetheris's), `tool_response`, `prompt`, `source`, `reason`, `trigger`,
`message`, `stop_hook_active`. The environment has `CLAUDE_PROJECT_DIR`, and
`CLAUDE_PLUGIN_ROOT` for a plugin's hooks; the provider keys are not in it.

| Exit | Meaning |
| :--- | :--- |
| 0 | success; stdout is read as JSON when it is JSON, and is context for `UserPromptSubmit` and `SessionStart` otherwise |
| 2 | block; stderr is the reason the model is given |
| other | not a block; shown to you, with whose hook it is |

JSON honoured: `continue: false` with `stopReason` (end the turn), `systemMessage`
(shown to you on one row; Ctrl+O opens a longer one), `decision: "block"` with `reason`, and under `hookSpecificOutput`
`permissionDecision` (`allow`, `deny`, `ask`) with `permissionDecisionReason`,
`updatedInput` (the call's arguments are changed; the permission rules are read
again, so a rewrite cannot get round a deny rule) and `additionalContext` (added
to the tool result or the prompt). `allow` skips the approval question but never
a `deny` rule. SessionStart output is added to the system prompt, after the
instructions file.

A hook's `timeout` (seconds) replaces `HOOK_TIMEOUT` for it; one that hangs is
killed and never stops the turn. `"async": true` starts it without waiting.
Hooks of a `type` other than `command` (`prompt`, `agent`) are listed as
unsupported in `/hooks` and `/doctor` and skipped.
