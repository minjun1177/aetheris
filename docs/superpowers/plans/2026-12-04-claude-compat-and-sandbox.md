# Claude Code Compatibility and Sandbox Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Claude Code hooks, agent files and installed plugins work in Aetheris unchanged, and an OS sandbox keeps model-run commands from writing outside the project or reaching the network; ship as 1.4.0.

**Architecture:** One module (`claudecompat.py`) owns Claude Code's vocabulary (tool names, argument names, matchers). Hooks, agents and plugins read Claude Code files through it; every existing discovery function (`skills.skill_dirs`, `commands.directories`, `mcp_client.config_paths`, `hooks.config_paths`) gains plugin entries. `sandbox.py` wraps the command line of `run_cmd`, `run_python` and auto-verify per OS.

**Tech Stack:** Python 3.10-3.14 stdlib only (ctypes on Windows), prompt_toolkit, bubblewrap, sandbox-exec.

**Spec:** `docs/superpowers/specs/2026-12-04-claude-code-compat-and-sandbox-design.md` (sections "Shared piece", 5, 6, 7, 8). Plan 1 (`2026-12-04-terminal-extras.md`) is done and merged.

## Global Constraints

- No new runtime dependencies. Python 3.10-3.14; Linux, macOS, Windows CI stay green.
- Tool names, `/set` setting names, slash commands and state layout are the compatibility contract (`tests/test_compat.py`): add, never rename.
- Small-model prompts unchanged except: an agents catalogue line when agents exist, and a `sandbox` parameter on `run_cmd`.
- Anything from a project directory or a plugin that runs a command asks first through `trust.py` (`decision`, `remember`, `is_trusted`), the way `.hooks.json` and `.mcp.json` already do via `app._settle_trust`.
- Tests are standalone scripts (`check(label, ok, extra)`), set `AETHERIS_HOME` to a temp dir and `config.CLAUDE_COMPAT`/`HOME` so the developer's real `~/.claude` is never read. Run with `/home/lzb/tmp/simple_harness/venv/bin/python tests/<file>.py`.
- New test files are listed in `docs/design.md`; new settings in `docs/configuration.md`; new commands in `tui.COMMANDS` and `docs/slash-commands.md` (`test_docs`, `test_registry` enforce it).
- Never `pkill -f`/`pgrep -f` a pattern that appears in the same command line.
- Commit messages: Conventional Commits, English, no Claude attribution trailers.

## Review Focus

- A cloned repo's `.claude/settings.json` hooks or `.claude/agents` must not run anything before the trust question is answered yes.
- A Claude Code hook that hangs, prints non-JSON, or exits 2 with no stderr must not hang or crash the turn.
- `SANDBOX on` with the OS tool missing must refuse the command, never run it unsandboxed.
- A plugin listed in `installed_plugins.json` whose `installPath` no longer exists must be skipped quietly (shown in `/plugin`, `/doctor`).
- `Stop` hooks that always block must not loop forever (cap 3 in a row).

---

### Task 1: `claudecompat.py` and Claude Code names in permission rules

**Files:** Create `aetheris/claudecompat.py`; Modify `aetheris/permissions.py` (rule parsing); Test `tests/test_claudecompat.py`.

**Produces:**
- `TOOLS: dict[str, tuple[str, dict[str, str]]]` exactly as the spec's table (Bash, BashOutput, KillShell, Read, Write, Edit, MultiEdit, Glob, Grep, LS, WebFetch, WebSearch, NotebookEdit, TodoWrite, Task, Agent, AskUserQuestion, Skill, ExitPlanMode).
- `to_aetheris(name: str) -> str` (unknown/`mcp__*` returned unchanged), `to_claude(tool: str) -> str` (first Claude name mapping to it, else unchanged).
- `input_for_hook(tool: str, args: dict) -> dict` - Claude field names for mapped args plus every original arg under its own name.
- `input_from_hook(tool: str, updated: dict) -> dict` - Aetheris args from Claude names; unknown keys dropped; `Grep.pattern` also sets `is_regex: True`.
- `matcher_matches(matcher: str, tool: str) -> bool` - `""`/`"*"` match all; else `re.fullmatch(matcher, name)` against the Claude name and the Aetheris name; invalid regex → exact string compare.
- Permission rules: `permissions.matches`/`rule_problem` accept `Bash(git push*)` etc. by translating the rule's tool name with `to_aetheris` first.

Tests: each mapping both ways; `input_for_hook("edit_file", {...})` has `file_path`, `old_string`, `new_string` and `filepath`; `input_from_hook` round trip; matchers `"Edit|Write"`, `"mcp__.*"`, `""`, a bad regex; a `.permissions.json` deny rule `Bash(rm *)` blocks `run_cmd` `rm x`.

Commit: `feat(compat): translate Claude Code tool names at the boundary`

---

### Task 2: Claude Code compatible hooks

**Files:** Modify `aetheris/hooks.py`, `aetheris/tools.py:3720-3800` (`dispatch_tool`, `_after_tool`), `aetheris/app.py` (turn loop ~4100-4200, `_run_turn_end_hooks` ~611, start-up, `/clear`, exit, `_project_config_files`/`_trust_summary` ~630-700, `/hooks` listing ~3248), `aetheris/context.py:379` (`_manage_context`, `compact`), `aetheris/subagent.py:118` (`_work`), `aetheris/tui.py:1304` (`_ask_approval`) and `tui.ask_the_driver` (Notification), `aetheris/doctor.py` (hook file errors already shown); Test `tests/test_claude_hooks.py`; Docs `docs/hooks.md`.

**Consumes:** Task 1.

**Behaviour (spec section 5, binding):**
- Files in run order: `~/.aetheris/hooks.json`; `~/.claude/settings.json` `hooks` when `CLAUDE_COMPAT`; plugin hooks (Task 4 appends to `config_paths`); `.hooks.json` (trust); `.claude/settings.json` and `.claude/settings.local.json` `hooks` (trust). A file with a top-level `"hooks"` object is Claude format: `{"hooks": {"PreToolUse": [{"matcher": "Bash", "hooks": [{"type": "command", "command": "...", "timeout": 60}]}]}}`. Aetheris format keeps working unchanged (its `pre_tool`/`post_tool`/`turn_end` are `PreToolUse`/`PostToolUse`/`Stop`, with permission-rule `match`).
- Events: `PreToolUse`, `PostToolUse`, `UserPromptSubmit`, `Stop`, `SubagentStop`, `SessionStart` (source startup/clear/compact/resume), `SessionEnd` (reason exit/clear), `PreCompact` (trigger auto/manual), `Notification` (approval prompt or question waiting).
- Claude-format stdin: `session_id`, `transcript_path`, `cwd`, `hook_event_name`, plus `tool_name` (`to_claude`), `tool_input` (`input_for_hook`), `tool_response`, `prompt`, `source`, `reason`, `trigger`, `message`, `stop_hook_active`. Env: `CLAUDE_PROJECT_DIR` (cwd), `CLAUDE_PLUGIN_ROOT` for plugin hooks, plus the existing `AETHERIS_*`. `providers.child_environment()` (no API keys). Per-hook `timeout` (seconds) else `HOOK_TIMEOUT`.
- Claude-format output: exit 0 → stdout parsed as JSON when it is JSON (plain stdout is context for `UserPromptSubmit`/`SessionStart`); exit 2 → block, stderr is the reason; other non-zero → non-blocking, shown to the user. JSON: `continue:false`+`stopReason` ends the turn; `systemMessage` shown; `decision:"block"`+`reason`; `hookSpecificOutput.permissionDecision` allow|deny|ask (+`permissionDecisionReason`), `.updatedInput` (via `input_from_hook`, applied to the call's arguments), `.additionalContext` (appended to the tool result / prompt / session context). `permissionDecision: allow` sets `config.POLICY_AUTO_ALLOW` but never overrides a `deny` rule (rules are checked before hooks already). `"type"` other than `"command"` → skipped, listed as unsupported by `/hooks`. `"async": true` → started, not waited for.
- `Stop`/`SubagentStop` block → the model gets the reason as a user message and continues; at most 3 consecutive blocks, then the turn ends with a note.
- `SessionStart` context is added to the system prompt (a section after the instructions file) - kept in a module variable read by `_refresh_system_prompt`.

**Produces (hooks.py):** `EVENTS` gains the Claude names; `run_event(event: str, payload: dict, tool: str = "", arguments: dict | None = None) -> Outcome` where `Outcome` has `block: bool`, `reason: str`, `permission: str`, `updated: dict | None`, `context: str`, `stop: bool`, `messages: list[str]`; `before_tool`/`after_tool`/`turn_ended` keep their signatures and results for Aetheris-format callers and also run Claude-format hooks through `run_event`.

Tests (fake hooks are tiny Python scripts written to a temp dir): PreToolUse exit 2 blocks with stderr; JSON `deny` blocks; `allow` skips the prompt but a deny rule still wins; `updatedInput` changes `command`; `additionalContext` reaches the result; PostToolUse block reason reaches the result; UserPromptSubmit exit 2 drops the prompt, plain stdout adds context; Stop block continues at most 3 times; SessionStart stdout appears in the system prompt; Notification fires when `_ask_approval` waits; a hanging hook is cut at its `timeout`; non-JSON stdout on exit 0 is ignored; untrusted `.claude/settings.json` hooks do not run and are offered for trust; `CLAUDE_COMPAT` off ignores `~/.claude/settings.json`.

Commit: `feat(hooks): run Claude Code hooks and events`

---

### Task 3: Custom subagents

**Files:** Create `aetheris/agents.py`; Modify `aetheris/subagent.py` (`run`, `prompt`), `aetheris/toolspec.py` (`spawn_agent` gains optional `agent` param), `aetheris/app.py` (`/agents defined`, trust for project agent dirs), `aetheris/systemprompt.py` (catalogue line); Test `tests/test_agents.py`; Docs `docs/agents.md`.

**Produces:**
- `agents.directories() -> list[tuple[str, str]]`: `.aetheris/agents`, `.claude/agents` (project, trust), `~/.aetheris/agents`, `~/.claude/agents` (only with `CLAUDE_COMPAT`); Task 4 appends plugin `agents/`.
- `agents.discover() -> tuple[dict[str, Agent], list[str]]` (`Agent`: name, description, tools: list|None, model, body, path); frontmatter parsed with `skills._parse_frontmatter`; first wins on name clash in the order above.
- `agents.resolve_model(spec: str) -> str` per spec ("inherit"/"" → current; sonnet/opus/haiku → `anthropic:claude-<family>-...` newest known id only when an Anthropic key is configured, else current with a note; `provider:model` as given).
- `subagent.run(task, context, model, isolation, agent="")`: with `agent`, prepend its body to the subagent prompt, restrict tools to `to_aetheris(tools)` (unknown dropped and reported; `DENIED` still applies), and use `resolve_model(agent.model)` unless `model` was given.
- System prompt lists `name: description` of each agent (only when any exist), like the skills catalogue.

Tests: discovery order/override; tools translated and restricted (a `Read`-only agent cannot `run_cmd`); `model: inherit`; untrusted project agents not loaded; catalogue line present only with agents; `CLAUDE_COMPAT` off ignores `~/.claude/agents`.

Commit: `feat(agents): load Claude Code subagent definitions`

---

### Task 4: Plugins

**Files:** Create `aetheris/plugins.py`; Modify `skills.skill_dirs`, `commands.directories`, `mcp_client.config_paths` (+`${CLAUDE_PLUGIN_ROOT}` expansion), `hooks.config_paths`, `agents.directories`, `app.py` (`/plugin` command, trust prompt per plugin), `tui.COMMANDS`, `doctor.CHECKS`; Test `tests/test_plugins.py`; Docs `docs/skills-and-mcp.md` (plugins section), `docs/slash-commands.md`.

**Produces:**
- `plugins.Plugin` (name, version, root, source "claude"|"local", enabled, problem).
- `plugins.discover() -> list[Plugin]`: Claude Code's `~/.claude/plugins/installed_plugins.json` (version 2; entries with `scope` user, or project with `projectPath == cwd`) filtered by `enabledPlugins` in `~/.claude/settings.json` (and project `.claude/settings.json`), only with `CLAUDE_COMPAT`; plus local dirs from `~/.aetheris/plugins.json` (`{"local": ["/abs/path", ...]}`). Missing `installPath` → `problem` set, not loaded.
- `plugins.active() -> list[Plugin]`: discovered, enabled, and trusted in Aetheris (`trust` keyed `plugin:<name>@<version>`).
- Contributions by convention under the root: `skills/`, `commands/`, `agents/`, `hooks/hooks.json`, `.mcp.json`. Name of a plugin command that clashes → `/<plugin>:<command>`.
- `/plugin` lists all (source, version, contributes, on/off/untrusted/problem); `/plugin add <dir>`, `/plugin remove <name>`, `/plugin enable|disable <name>`.
- Trust: on start, each discovered-but-undecided plugin is asked about once (shows hooks commands first), through the same flow as project configs.

Tests: a fake `~/.claude/plugins` tree with one enabled and one disabled plugin; project-scope entry for another dir ignored; missing installPath reported; skills/commands/agents/hooks/mcp contributed only after trust; `${CLAUDE_PLUGIN_ROOT}` expanded; `/plugin add` persists; command name clash namespaced.

Commit: `feat(plugins): use Claude Code plugins and local plugin folders`

---

### Task 5: Sandbox

**Files:** Create `aetheris/sandbox.py`, `aetheris/winsandbox.py` (ctypes, imported only on Windows); Modify `shell_session.start` (`aetheris/shell_session.py:403`), `vm.py:418` Popen, `verify.py:357`, `toolspec.py` (`run_cmd.sandbox` bool param, default true), `tools.py` (a `sandbox: false` call always asks, even in auto mode / allow rule; sandbox-looking failure hint), `config.py` (`SANDBOX = False`, `SANDBOX_NETWORK = False`), `doctor.CHECKS`; Test `tests/test_sandbox.py`; Docs `docs/running-commands.md` (Sandbox section), `docs/configuration.md`.

**Produces:**
- `sandbox.available() -> tuple[bool, str]` (tool present for this OS, else install hint).
- `sandbox.wrap(command: str, writable: list[str]) -> tuple[list[str] | str, dict]` - argv (or command) and extra Popen kwargs; raises `sandbox.Unavailable(hint)` when on and unavailable.
- Linux: `bwrap --ro-bind / / --dev /dev --proc /proc --bind <w> <w>... --bind <scratch> /tmp --unshare-net (unless SANDBOX_NETWORK) --unshare-pid --die-with-parent -- /bin/sh -c <command>`.
- macOS: `sandbox-exec -p <profile> /bin/sh -c <command>`, profile = `(version 1)(allow default)(deny file-write*)(allow file-write* (subpath w)... (literal "/dev/null") (subpath "/dev/fd") (regex #"^/dev/tty"))` + `(deny network*)(allow network* (local unix))` unless `SANDBOX_NETWORK`.
- Windows: `winsandbox.run_low_integrity(command, writable)`: duplicate token, set Low integrity (S-1-16-4096), `CreateProcessAsUserW` with pipes; label writable dirs low (`(OI)(CI)` no-write-up) remembering prior labels in `~/.aetheris/sandbox-labels.json` and restoring on `/set SANDBOX off` and exit; restore leftovers at next start. Network not blocked (doctor says so).
- `writable` = project root, `/add-dir` dirs, per-session scratch dir.

Tests: Linux (skip if no bwrap, but assert refusal when missing): write inside project ok, write to `$HOME/x` fails, network (`python -c "socket.create_connection(('1.1.1.1',53),2)"`) fails, `sandbox: false` call asks even in auto mode; tool missing → refused with hint (monkeypatch `shutil.which`). macOS/Windows: same assertions, run in CI; Windows label restore round trip.

Commit: `feat(sandbox): confine model-run commands on Linux, macOS and Windows`

---

### Task 6: Release 1.4.0

- [ ] Version 1.4.0 in `aetheris/__init__.py` (and wherever `.github/check_version.py` checks); CHANGELOG `## Unreleased` → `## 1.4.0 - 2026-12-04` with the hooks/agents/plugins/sandbox entries; README feature list; `tests/test_compat.py` extended with the new commands/settings.
- [ ] Full sweep; commit `chore(release): 1.4.0`.
- [ ] Ask the user before pushing the tag / running the publish workflow.
