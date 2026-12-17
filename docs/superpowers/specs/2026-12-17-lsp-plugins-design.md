# LSP servers from plugins - design

Date: 2026-12-17. Status: approved approach (1), design awaiting approval.

## Intent

Plugins from Claude Code's marketplace are starting to declare language
servers (`lspServers`). Aetheris already loads Claude Code plugins (skills,
commands, agents, hooks, MCP); a plugin that also declares an LSP server
should work here the way it works in Claude Code, without the plugin author
doing anything for Aetheris. All twelve official `*-lsp` plugins declare
their server inline in `plugin.json`, so inline declarations are the main
case, not an edge case.

What the model gains, as in Claude Code:

* **Diagnostics after edits** - after it edits or writes a file a server
  handles, the errors and warnings that server reports are appended to the
  tool result.
* **An `lsp` tool** - read-only code navigation through the server.

## Goals

* Read LSP declarations in Claude Code's format: `.lsp.json` at the plugin
  root, and `lspServers` in `plugin.json` as a `.json` path, an inline map,
  or an array of either. `.lsp.json` first, then each declared entry in
  order; a later server name replaces an earlier one.
* Validate each server config as Claude Code does: a strict object, unknown
  keys fail. Fields: `command` (required; no spaces unless it starts with
  `/`), `extensionToLanguage` (required, at least one entry, keys start with
  `.`), `args`, `transport` (`stdio` | `socket`; both run over stdio),
  `env`, `initializationOptions`, `settings`, `workspaceFolder`,
  `startupTimeout`, `shutdownTimeout`, `requestTimeout` (positive integers,
  ms), `restartOnCrash` (bool, default true), `maxRestarts` (integer >= 0),
  `diagnostics` (bool, default true). An invalid server is skipped and its
  reason shown in `/plugin`; the plugin's other parts still load.
* `${CLAUDE_PLUGIN_ROOT}`, `${CLAUDE_PLUGIN_DATA}` and `${CLAUDE_PROJECT_DIR}`
  resolve in `command`, `args`, `env` and `workspaceFolder`, and the three
  are exported to the server process.
* Servers start lazily: the first time a tool writes or edits a file with a
  matching extension, or the `lsp` tool is called on one. Spawned by command
  name from `PATH`. A missing binary is recorded as
  `Executable not found in $PATH: "<binary>"`, shown in `/plugin`, and tried
  again on the next matching file.
* The `lsp` tool offers Claude Code's nine operations: `goToDefinition`,
  `findReferences`, `hover`, `documentSymbol`, `workspaceSymbol`,
  `goToImplementation`, `prepareCallHierarchy`, `incomingCalls`,
  `outgoingCalls`. Lines and characters are 1-based, as shown in editors.
* The tool is hidden from the model while no active plugin declares an LSP
  server (Claude Code keeps it inactive until a code-intelligence plugin is
  installed).

## Non-goals

* LSP servers configured anywhere but a plugin (settings, project files).
* Installing language server binaries.
* Socket transport as a real transport (accepted, run as stdio - Claude
  Code does the same).
* Editing operations: rename, formatting, code actions.
* Installing plugins from a marketplace; this reads what is installed.

## Anti-goals (failure even if it "works")

* A server from a plugin the person has not trusted starts. LSP servers run
  a binary, so they sit behind the existing `trust.plugin_decision` gate
  with hooks and MCP; nothing new is asked.
* A turn hangs on a slow or dead server. Every wait is bounded.
* Provider API keys reach the server process.
* The same problem reported twice, once by the linter and once by the server.

## Constraints

* No new dependencies: stdlib JSON-RPC with `Content-Length` framing.
* Tool calls run synchronously (`dispatch_tool`); the server's replies are
  read on a thread and handed over with events, as `mcp_client` does.
* Windows: `.cmd`/`.bat` commands need `cmd /c`, and no console window -
  the same handling `mcp_client._StdioTransport` has.
* Text protocol and native tool calling both see the tool (`toolspec`).

## Approaches

1. **Read the format and run the servers (chosen).** Full parity: config,
   lazy start, diagnostics after edits, `lsp` tool. Larger, but a plugin
   works the moment it is installed - which is the point.
2. **Format only now.** Parse, validate and list in `/plugin`; run later.
   Small, but an installed LSP plugin would do nothing.
3. **A library (pygls, multilspy).** Dropped: a new dependency for what
   is a few hundred lines of client code.

## Design

### Config (`plugins.py`)

* `CONVENTION["lsp"] = ".lsp.json"`, `_DECLARED["lsp"] = "lspServers"`.
* For `lsp` only, an inline object (or inline objects inside the array) is
  read, not reported as unsupported. MCP keeps its current behaviour.
* A new `lsp_servers(plugin)` returns the merged, validated map in Claude
  Code's order, plus the list of problems (invalid server, unreadable file).
* Two active plugins claiming one extension: the first in discovery order
  wins, and `/plugin` shows the conflict on the other. *(Builder's call:
  Claude Code's rule is not documented.)*

### Runtime (`aetheris/lsp.py`, new)

* `Server` - one process per (plugin, server name). Popen with stdin/stdout
  pipes in binary mode, `start_new_session` / `CREATE_NO_WINDOW` as for MCP
  servers, cwd = workspace folder. Environment: `providers.child_environment()`
  plus the config's `env` plus the three exported variables. Not run in the
  sandbox: it is long-running and its plugin is trusted, as with MCP
  servers.
* Handshake: `initialize` (rootUri and `workspaceFolders` = `workspaceFolder`,
  default the project root; `initializationOptions`; client capabilities for
  the nine operations, `publishDiagnostics`, `workspace.configuration`,
  hierarchical document symbols; position encoding UTF-16), then
  `initialized`, then `workspace/didChangeConfiguration` with `settings`
  when given.
* Requests from the server: `workspace/configuration` answers each item
  from `settings` by its dotted `section` (null when absent);
  `client/registerCapability`, `window/workDoneProgress/create` and
  `window/showMessageRequest` get null; anything else gets MethodNotFound.
  `logMessage`/`showMessage` go to a short stderr-style tail for `/plugin`.
* Documents: `didOpen` with the file's text on first touch; afterwards
  `didChange` (full text, version + 1) and `didSave` whenever the text on
  disk differs from what was last sent. Before every `lsp` call the file is
  re-read, so edits made through `run_cmd` are seen too.
* Timeouts: `requestTimeout` default 60 s. `startupTimeout` unset means the
  server is never killed for slowness, but a caller stops waiting after
  `requestTimeout` and gets an error. Crashes restart on the next use while
  `restartOnCrash` and fewer than `maxRestarts` restarts (default 3,
  *builder's call*). On exit: `shutdown` then `exit` for all servers in
  parallel, then terminate; the wait is `shutdownTimeout` when the plugin
  sets it, otherwise 5 s (*builder's call* - Claude Code's 60 s default
  would hold the terminal on quit).

### Diagnostics after edits (`tools.py`, `diagnostics.py`)

* In the after-tool path, where `diagnostics.check(written)` runs now (after
  hooks, so a formatter's fixes are not reported): paths a server handles
  with `diagnostics: true` go to the server; the rest go to the linter as
  today. A server that fails to start falls back to the linter for that
  file, so nothing is checked less than it is now.
* Only **new** issues are reported, as in Claude Code: the diagnostics the
  server held for the file before the edit are the baseline, and an issue
  matching one by severity, code, source and message is left out. Errors
  and warnings only. On a file's first touch there is no baseline (the
  server opens it with the edit already made), so all its errors and
  warnings count as new, within the same cap. *(Builder's call: opening
  the file before the edit would block every first edit on a server start.)*
* Wait: up to `LSP_DIAGNOSTICS_WAIT` (new config, 3 s) for a
  `publishDiagnostics` for that file after the change, then 0.3 s more for
  a second publish (many servers publish twice). No publish in time means
  nothing is reported.
* Text appended to the result:
  `[Diagnostics] Found N new diagnostic issues in M files. Fix them before going on:`
  then `path:line:col: error: message [source code]` lines, capped at
  `LINT_OUTPUT_CHARS`. On screen, one muted line, as the linter's warning.

### The `lsp` tool (`toolspec.py`, `tools.py`)

* `lsp(operation, file_path, line, character, query)`; aliases `filePath`,
  `path`. `query` is for `workspaceSymbol` and required there.
* `file_path` passes `_read_outside` and the key-file guard like every
  reading tool. No server for the extension: an error naming the extension
  and, when a plugin's server failed, why.
* Characters are converted from 1-based code points to 0-based UTF-16 using
  the line's text.
* Results: paths relative to the project, 1-based, each location with its
  source line; at most 50 entries with "N more" after. Hover: the text
  (markdown kept as is), trimmed. `documentSymbol`: an indented tree.
  `incomingCalls` / `outgoingCalls` at a position do `prepareCallHierarchy`
  first, as Claude Code's tool does.
* Read-only: added to `permissions._READING` and the "search" spinner kind;
  a Claude Code `LSP` rule maps to `lsp`. Available to sub-agents.
* Hidden (`exclude`) while `lsp.configured()` is empty.

### Visibility (`/plugin`)

* `contributes()` lists `lsp`; the plugin's detail rows list each server
  with its extensions and state: not started, running, or failed with the
  reason (missing executable, invalid config, startup timeout, crashed N
  times).

## Testing

* `tests/fakes/fake_lsp.py`: a scripted stdio server (Content-Length) that
  answers the handshake, records what it receives, publishes diagnostics on
  `didChange`, and answers definition / references / hover from a script.
* Unit: config merge order and validation (inline, path, array, unknown
  key, bad command), placeholder resolution, UTF-16 conversion, new-only
  diagnostics, request timeout, crash restart limit, untrusted plugin never
  starts a server.
* End to end: an edit through `edit_file` with the fake server gets the
  diagnostics line; a linter-only file still gets the linter.
* By hand: the installed `rust-analyzer-lsp` plugin with `rust-analyzer`.

## Docs

`docs/skills-and-mcp.md` (plugins: LSP servers), `docs/tools.md` (`lsp`),
CHANGELOG.

## Left to the builder

Calls marked *builder's call* above; output wording; the name and place of
the per-plugin data directory behind `${CLAUDE_PLUGIN_DATA}` (under the
Aetheris home, created on first use).
