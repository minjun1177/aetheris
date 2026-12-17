# LSP Servers from Plugins Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** A plugin that declares `lspServers` (Claude Code's format) gives Aetheris diagnostics after edits and a read-only `lsp` tool, as it does in Claude Code.

**Architecture:** `plugins.py` reads and validates the declarations (it already reads hooks and MCP the same way). A new `aetheris/lsp.py` holds the stdio JSON-RPC client, one `Server` per declared server, started lazily, and a small manager keyed by file extension. `tools.py` routes written files to it before the linter, and gets an `lsp` tool.

**Tech Stack:** Python stdlib only (`subprocess`, `threading`, `json`). Tests are scripts with `check()` and `sys.exit(1 if failures else 0)`, as `tests/test_plugins.py`.

**Spec:** `docs/superpowers/specs/2026-12-17-lsp-plugins-design.md`

## Global Constraints

- No new dependency. `toolspec.py` keeps importing nothing local (`tests/test_docs.py` checks).
- Nothing from a plugin starts before `plugins.active()` lists it (trust gate).
- Server process environment: `providers.child_environment()` + the config's `env` + `CLAUDE_PLUGIN_ROOT`, `CLAUDE_PLUGIN_DATA`, `CLAUDE_PROJECT_DIR`. Never the provider keys.
- `requestTimeout` default 60000 ms; `restartOnCrash` default true; `maxRestarts` default 3; `diagnostics` default true; exit wait = `shutdownTimeout` if set, else 5 s.
- Every wait bounded; no tool call blocks longer than `requestTimeout` (or `LSP_DIAGNOSTICS_WAIT` + 0.3 s for diagnostics).
- Missing binary message, verbatim: `Executable not found in $PATH: "<command>"`.
- Diagnostics header, verbatim: `[Diagnostics] Found N new diagnostic issues in M files. Fix them before going on:`
- Run tests with `/home/lzb/.local/share/pipx/venvs/aetheris/bin/python tests/test_x.py` from the repo root, throwaway `HOME`, `AETHERIS_KEYRING=off`, `PYTHONIOENCODING=utf-8`, stdin `/dev/null` (`.claude/CLAUDE.md`).
- Commit messages: Conventional Commits, types feat/fix/docs/style/refactor/test/chore/ci only, no Claude attribution trailers.

## Review Focus

1. **A server that writes a banner or logs to stdout before the first frame** - the reader must skip non-frame bytes up to the next `Content-Length:` header, not die. Test in Task 2 (`fake_lsp.py --banner`).
2. **Non-ASCII text before the cursor** (Korean identifiers, emoji) - `character` is converted to UTF-16; a test with `"한글 = foo"` and an emoji line in Task 3.
3. **The edited file is outside every server's extensions, or the server for it fails to start** - the linter still runs on it (no file checked less than today). Test in Task 4.
4. **The model calls `lsp` while no plugin declares a server, or on an untrusted plugin's file type** - an `[Error]` naming the extension, no process started. Test in Task 5.
5. **A server that never answers / crashes mid-request** - the call returns an error after `requestTimeout`, the crash is counted, restart stops at `maxRestarts`. Tests in Task 2.

---

### Task 1: Read and validate `lspServers` in plugins

**Files:**
- Modify: `aetheris/plugins.py` (`CONVENTION`, `_DECLARED`, `_declared`, `unsupported`, `contributes`; new functions below)
- Test: `tests/test_lsp.py` (new; header copied from `tests/test_plugins.py:1-55`: temp HOME/AETHERIS_HOME, `CLAUDE_COMPAT = True`, `check()`, `write()`)

**Interfaces:**
- Produces:
  - `plugins.LSP_FIELDS: frozenset` - the 14 keys of the spec's field list.
  - `plugins.lsp_problem(name: str, spec) -> str` - `""` when valid, else one line naming the field.
  - `plugins.lsp_servers(plugin: Plugin) -> tuple[dict[str, dict], list[str]]` - merged valid configs by server name, and problems. Order: `.lsp.json` first, then each `lspServers` entry (path, inline map, or array of either) in order; later name replaces earlier.
  - `contributes(plugin)` includes `"lsp"` when `lsp_servers(plugin)[0]` is non-empty.

- [ ] **Step 1: Write the failing tests** in `tests/test_lsp.py`, section `print("config")`. Make plugins with `write()` and call `plugins._build(name, root, "local", True)`:
  - inline map: `{"lspServers": {"gopls": {"command": "gopls", "extensionToLanguage": {".go": "go"}}}}` → `lsp_servers(p)[0] == {"gopls": {...}}`, problems `[]`.
  - `.lsp.json` with `gopls` (args `["a"]`) plus inline `gopls` (args `["b"]`) → args `["b"]` (later wins).
  - `"lspServers": ["extra.json", {"pyright": {...}}]` → both names present.
  - unknown key `"color": 1` → server absent, a problem containing `color`.
  - `command: "go pls"` → problem; `command: "/opt/my tools/gopls"` → valid.
  - `extensionToLanguage: {}` and `{"go": "go"}` → problems.
  - `startupTimeout: 0`, `maxRestarts: -1`, `diagnostics: "yes"` → problems.
  - `"lspServers": "../outside.json"` → in problems, not read.
  - `"lsp" in plugins.contributes(p)`; `plugins.unsupported(p)` has no entry about the inline object.
  - an MCP inline object is still reported by `unsupported()` (unchanged behaviour).
- [ ] **Step 2: Run** `python tests/test_lsp.py` → FAIL (`lsp_servers` missing).
- [ ] **Step 3: Implement.** `CONVENTION["lsp"] = ".lsp.json"`, `_DECLARED["lsp"] = "lspServers"`. In `_declared`, when `kind == "lsp"` an inline dict is not a skip (return it to `lsp_servers` through a separate helper `_lsp_entries(plugin) -> list` of dicts/paths in order); MCP keeps its skip. Validation follows the spec's field table: `command` str, no space unless it starts with `/`; `extensionToLanguage` non-empty dict, keys start with `.`, values str; `args` list of str; `transport` in `("stdio", "socket")`; `env` dict of str; `workspaceFolder` str; the three timeouts int > 0; `maxRestarts` int >= 0; `restartOnCrash`, `diagnostics` bool (`bool` is not an int here: reject `True` for timeouts).
- [ ] **Step 4: Run** `python tests/test_lsp.py` and `python tests/test_plugins.py` → both pass.
- [ ] **Step 5: Commit** `feat(plugins): read lspServers declarations`.

### Task 2: The stdio JSON-RPC server client

**Files:**
- Create: `aetheris/lsp.py` (module docstring in the house style: what and why)
- Create: `tests/fakes/fake_lsp.py`
- Test: `tests/test_lsp.py` (section `print("server")`)

**Interfaces:**
- Consumes: a validated spec dict from Task 1.
- Produces:
  - `class LSPError(Exception)`
  - `resolve(spec: dict, plugin_root: str, plugin_name: str, project: str) -> dict` - `${CLAUDE_PLUGIN_ROOT}`, `${CLAUDE_PLUGIN_DATA}`, `${CLAUDE_PROJECT_DIR}` replaced in `command`, `args`, `env` values, `workspaceFolder`. Data dir: `paths.state("plugin-data", paths.safe_name(plugin_name))`, created on first use.
  - `class Server(name: str, spec: dict, plugin_root: str, plugin_name: str, project: str)` with:
    - `start() -> None` - spawn + `initialize` + `initialized` (+ `workspace/didChangeConfiguration` when `settings`). Raises `LSPError('Executable not found in $PATH: "<command>"')` when `shutil.which` finds nothing.
    - `request(method: str, params: dict) -> object` - waits `requestTimeout`; raises `LSPError` on timeout, error reply, or process death.
    - `notify(method: str, params: dict) -> None`
    - `diagnostics: dict[str, list]` (uri → latest list), `published(uri: str, since: int, timeout: float) -> bool` - True once a `publishDiagnostics` for `uri` arrived with sequence number > `since`; `seq: int` counter of publishes.
    - `ensure() -> None` - start if idle; restart after a crash while `restartOnCrash` and `restarts < maxRestarts`; else raise `LSPError` with `problem`.
    - `close(wait: float) -> None` - `shutdown` request, `exit` notification, terminate after `wait`.
    - `state: str` in `"idle" | "running" | "failed"`, `problem: str`, `restarts: int`, `log_tail: collections.deque(maxlen=20)`.
- `fake_lsp.py --log calls.jsonl [--script s.json]`: Content-Length framing on stdin/stdout; logs every received message as one JSON line; answers `initialize` (capabilities for all nine operations), `shutdown`; on `didOpen`/`didChange` publishes `script["diagnostics"][basename]` (list, default `[]`) with LSP shape; answers `textDocument/definition`, `references`, `hover`, `documentSymbol`, `workspace/symbol`, `implementation`, `prepareCallHierarchy`, `callHierarchy/incomingCalls|outgoingCalls` from `script[method]` (default `null`); flags: `--banner` (writes `hello\n` to stdout before anything), `--silent METHOD` (never answers it), `--crash METHOD` (exits 3 on it), `--ask-config` (sends `workspace/configuration` for section `"fake.option"` after `initialized` and logs the answer), `--slow-start S`, `--no-publish` (never sends `publishDiagnostics`), `--echo-env` (answers `hover` with the sorted names in its `os.environ`).

- [ ] **Step 1: Write the failing tests** (spec built inline, `command: sys.executable`, `args: [FAKE, "--log", LOG, ...]`):
  - `resolve()` replaces all three placeholders in each field; `CLAUDE_PLUGIN_DATA` dir exists afterwards.
  - start + `request("textDocument/hover", ...)` returns the scripted value; log shows `initialize` then `initialized`; `initialize.params.rootUri` is the project's file URI; `initializationOptions` passed through.
  - `settings: {"fake": {"option": 7}}` with `--ask-config` → logged answer `[7]`; `didChangeConfiguration` sent with the settings.
  - `--banner` → requests still work.
  - `--silent textDocument/hover`, `requestTimeout: 300` → `LSPError` within ~0.3-2 s.
  - `--crash textDocument/hover` → `LSPError`; `ensure()` restarts (`restarts == 1`); with `maxRestarts: 0` → `state == "failed"`, `ensure()` raises; with `restartOnCrash: false` the same.
  - `command: "no-such-lsp-xyz"` → `LSPError` text `Executable not found in $PATH: "no-such-lsp-xyz"`.
  - env: set `OPENAI_API_KEY` in `os.environ`; `--echo-env` hover answer → `OPENAI_API_KEY` absent, `CLAUDE_PLUGIN_ROOT` present.
  - `close(1)` → log has `shutdown` and `exit`; process gone.
- [ ] **Step 2: Run** → FAIL (no `aetheris.lsp`).
- [ ] **Step 3: Implement.** Popen in binary mode (`stdin`/`stdout` PIPE, `stderr` to a drain thread into `log_tail`), `cwd` = workspace folder, `start_new_session=True` on POSIX / `CREATE_NO_WINDOW` on Windows, `.cmd`/`.bat` wrapped in `cmd /c` - reuse `mcp_client.StdioTransport._argv`'s logic by moving it to a module-level `mcp_client.stdio_argv(command: str, args: list) -> list` that both call (keep `_argv` delegating). Reader thread: read header lines until a `Content-Length:` line and a blank line (skip anything else), read that many bytes, `json.loads`; replies resolve a per-id `threading.Event` slot; server requests answered as the spec lists (`workspace/configuration` → for each item the value at dotted `section` in `settings`, else `None`; `client/registerCapability`, `window/workDoneProgress/create`, `window/showMessageRequest` → `None`; else error `-32601`); `window/logMessage`/`showMessage` → `log_tail`. Client capabilities: `textDocument.{synchronization, publishDiagnostics, definition, references, hover(contentFormat ["markdown","plaintext"]), documentSymbol(hierarchicalDocumentSymbolSupport true), implementation, callHierarchy}`, `workspace.{configuration true, workspaceFolders true, symbol}`, `general.positionEncodings ["utf-16"]`. `startupTimeout` set → `initialize` waits that long and the process is killed past it; unset → `initialize` waits `requestTimeout` for the caller but the process is not killed.
- [ ] **Step 4: Run** `python tests/test_lsp.py` → pass. Also `python tests/test_mcp_lazy.py` and `tests/test_plugins.py` (the `_argv` move).
- [ ] **Step 5: Commit** `feat(lsp): add a stdio language server client`.

### Task 3: Manager, documents and positions

**Files:**
- Modify: `aetheris/lsp.py`
- Test: `tests/test_lsp.py` (section `print("manager")`)

**Interfaces:**
- Consumes: `plugins.active()`, `plugins.lsp_servers()`, `Server`.
- Produces:
  - `configured() -> dict[str, tuple[str, str, dict]]` - lower-case extension → `(plugin name, server name, spec)`, from `plugins.active()` in order; first claim wins.
  - `conflicts() -> list[str]` - `"<ext>: <plugin>/<server> is shadowed by <plugin>/<server>"`.
  - `server_for(path: str) -> Server | None` - the shared `Server` instance (one per plugin+name), not started.
  - `sync(path: str) -> tuple[Server, str, int]` - `ensure()`, then `didOpen` (first time; `languageId` from `extensionToLanguage`) or `didChange` full text + `didSave` when the disk text differs from what was last sent; returns `(server, uri, seq before the send)`.
  - `position(path: str, line: int, character: int) -> dict` - 1-based code points → 0-based UTF-16 `{"line", "character"}`; character clamped to the line's end.
  - `status() -> list[tuple[str, str, str, str]]` - `(plugin, server, ".go .mod", state or problem)` for `/plugin`.
  - `shutdown() -> None` - all running servers closed in parallel threads; registered with `atexit`.
  - `project_root() -> str` - `systemprompt._project_root()`.

- [ ] **Step 1: Write the failing tests**, with a local plugin declaring the fake for `.fk`, trusted with `trust.remember_plugin(p.key, True)` after `plugins.add_local(root)`:
  - untrusted: `configured() == {}`, `server_for("a.fk") is None`, no log file written.
  - trusted: `configured()[".fk"][1] == "fake"`; a second plugin claiming `.fk` → `conflicts()` names both, the first wins.
  - `sync("a.fk")` twice with no change → one `didOpen`, no `didChange`; after editing the file → `didChange` with version 2 and the full text, then `didSave`.
  - `position()` on line `"한글 = foo"`, character 6 (the `f`... count: 한,글,space,=,space,f → 6) → `{"line": 0, "character": 5}`; emoji line `"😀x"`, character 2 → `{"character": 2}`; character 99 → clamped to the UTF-16 length.
  - `status()` row shows `running` after sync, `Executable not found in $PATH: "..."` for a bad command.
  - `shutdown()` → log has `exit`.
- [ ] **Step 2: Run** → FAIL.
- [ ] **Step 3: Implement** in `aetheris/lsp.py`. Servers cached in a module dict keyed by `(plugin.key, server name)`; a lock around creation. Text read as UTF-8 with `errors="replace"`; last-sent text kept per uri.
- [ ] **Step 4: Run** → pass.
- [ ] **Step 5: Commit** `feat(lsp): start servers by file extension and sync documents`.

### Task 4: Diagnostics after edits

**Files:**
- Modify: `aetheris/lsp.py` (new function), `aetheris/tools.py` (after-tool path at the `diagnostics.check(written)` call, ~line 4271), `aetheris/config.py` (beside `LINT_*`, ~line 482)
- Test: `tests/test_lsp.py` (section `print("diagnostics after edits")`), driving `tools.dispatch_tool("write_file", ...)` as `tests/test_diagnostics.py:39` does (`config.AUTO_ALLOW = True`, `config.GIT_AUTO_COMMIT = False`).

**Interfaces:**
- Consumes: `sync()`, `Server.published()`, `Server.diagnostics`.
- Produces:
  - `config.LSP_DIAGNOSTICS_WAIT = 3.0` (seconds; with a comment line as its neighbours have).
  - `lsp.after_write(paths: list[str]) -> tuple[str, list[str]]` - `(text, handled)`. `handled` = the paths a running server with `diagnostics: true` took; text = `""` or the header from Global Constraints followed by `rel/path:line:col: error|warning: message [source code]` lines (1-based; severity 1→error, 2→warning; 3/4 dropped), capped at `config.LINT_OUTPUT_CHARS` with `...[more diagnostics cut]`. A path whose server raises `LSPError` is not in `handled`.
  - In `tools.py`: `text, handled = lsp.after_write(written)`; `linted = diagnostics.check([p for p in written if p not in handled])`; both appended; on screen `⚠ the language server found problems` (same style as the linter line) when `text`.

New-only rule: baseline = `server.diagnostics.get(uri, [])` taken before `sync`; an item is old when an item in the baseline has equal `(severity, code, source, message)`.

- [ ] **Step 1: Write the failing tests** (fake script: `diagnostics["bad.fk"] = [{range at line 2 col 4, severity 1, message "undefined: x", source "fake", code "E1"}, {severity 3, message "hint"}]`):
  - `write_file bad.fk` → result contains `[Diagnostics] Found 1 new diagnostic issues in 1 files` and `bad.fk:3:5: error: undefined: x [fake E1]`; no `hint`.
  - write `bad.fk` again with the same diagnostics → no `[Diagnostics]` (nothing new).
  - `good.fk` (scripted `[]`) → no `[Diagnostics]`.
  - `diagnostics: false` in the spec → no LSP text, and `handled` is empty.
  - a `.py` file with a syntax error while the fake serves only `.fk` → the linter's `[Diagnostics]` still appears (Review Focus 3).
  - plugin declaring `.py` with `command: "no-such-lsp-xyz"` → a broken `.py` still gets the linter's text, and the write succeeds.
  - fake with `--no-publish` and `LSP_DIAGNOSTICS_WAIT = 0.5` → the write returns in < 2 s with no LSP text.
- [ ] **Step 2: Run** → FAIL.
- [ ] **Step 3: Implement** `after_write`: per path, `sync`, then `published(uri, since, LSP_DIAGNOSTICS_WAIT)`, then a 0.3 s settle for a second publish; then the glue in `tools.py`.
- [ ] **Step 4: Run** `tests/test_lsp.py` and `tests/test_diagnostics.py` → pass.
- [ ] **Step 5: Commit** `feat(lsp): report new diagnostics after edits`.

### Task 5: The `lsp` tool

**Files:**
- Modify: `aetheris/toolspec.py` (new `Tool` after `find_symbol`; an `unavailable` hook used by `prompt_schema` and `native_schema`), `aetheris/tools.py` (handler + `_handlers()` entry + set `toolspec.unavailable`), `aetheris/lsp.py` (`operate`), `aetheris/permissions.py:293` (`_READING`), `aetheris/toolspin.py:40` (search kind), `aetheris/claudecompat.py:13` (`TOOLS`)
- Test: `tests/test_lsp.py` (section `print("lsp tool")`); `tests/test_registry.py` must still pass.

**Interfaces:**
- Consumes: `sync`, `position`, `Server.request`, `configured`.
- Produces:
  - `Tool(name='lsp', params=(operation, file_path [aliases filePath, path], line, character, query [optional]))`; description lists the nine operations and says lines/characters are 1-based.
  - `toolspec.unavailable = lambda name: False` (module variable; both schema functions skip `tool.name` when it returns True). `tools.py` sets it to `lambda name: name == "lsp" and not lsp.configured()`.
  - `lsp.operate(operation: str, path: str, line: int, character: int, query: str = "") -> str`
  - `handle_lsp(operation, file_path, line=1, character=1, query="") -> str` in `tools.py`: `_as_path`, `_read_outside("lsp", path)`, then `lsp.operate`.
  - `claudecompat.TOOLS["LSP"] = ("lsp", {"operation": "operation", "filePath": "file_path", "line": "line", "character": "character", "query": "query"})`.

Output rules (from the spec): locations as `rel/path:line:col` + `  <source line stripped>`, 1-based, at most 50 then `... N more`; hover text trimmed to 4000 chars; `documentSymbol` as an indented tree `name (kind) line N`; `incomingCalls`/`outgoingCalls` call `textDocument/prepareCallHierarchy` first and use its first item; `workspaceSymbol` without `query` → `[Error] workspaceSymbol needs a query.`; unknown operation → `[Error]` listing the nine; no server → `[Error] No language server handles <ext> files.` plus the server's `problem` when it failed.

- [ ] **Step 1: Write the failing tests** (fake scripted with a definition `Location` in `b.fk` line 0, references list of 60, hover markdown, a nested documentSymbol, prepareCallHierarchy item, incomingCalls list):
  - `tools.dispatch_tool("lsp", {"operation": "goToDefinition", "filePath": "a.fk", "line": 1, "character": 1})` → `b.fk:1:1`; the fake's log shows `position {"line": 0, "character": 0}`.
  - `findReferences` → 50 lines and `... 10 more`.
  - `hover` → the markdown text; `documentSymbol` → child indented under parent.
  - `incomingCalls` → log shows `prepareCallHierarchy` before `callHierarchy/incomingCalls`.
  - `workspaceSymbol` without query → the error.
  - `a.zz` → `No language server handles .zz files.`
  - with no trusted plugin: `"lsp" not in [t["name"] for t in toolspec.native_schema()]` and `'"lsp"' not in toolspec.prompt_schema()`; with one → present in both.
  - a file outside the project → `_read_outside` refusal (no fake log entry).
  - `permissions._CLAUDE_GROUPS["Read"]` contains `"lsp"`; `claudecompat.to_aetheris("LSP") == "lsp"` and `claudecompat.to_claude("lsp") == "LSP"`.
- [ ] **Step 2: Run** → FAIL.
- [ ] **Step 3: Implement** as in Interfaces.
- [ ] **Step 4: Run** `tests/test_lsp.py`, `tests/test_registry.py`, `tests/test_native_tools.py`, `tests/test_subagent.py`, `tests/test_permissions.py`, `tests/test_claudecompat.py` → pass.
- [ ] **Step 5: Commit** `feat(lsp): add the read-only lsp tool`.

### Task 6: `/plugin`, trust screen, docs, and a real server

**Files:**
- Modify: `aetheris/app.py` (`_plugin_rows` ~1070: one `runs <server>` row per LSP server, `command args`, like the MCP rows; plugin detail view: one row per `lsp.status()` entry and each `lsp.conflicts()` line), `README.md`/`docs/tools.md` (`lsp` documented; "equips the model with 48 tools" → 49), `docs/skills-and-mcp.md` (Plugins: LSP servers paragraph - what is read, lazy start, missing binary, diagnostics, `lsp` tool), `docs/configuration.md` (`LSP_DIAGNOSTICS_WAIT` row), `docs/design.md` (`tests/test_lsp.py` bullet), `ARCHITECTURE.md` (`lsp.py` row near `diagnostics.py`, `test_lsp.py` row), `CHANGELOG.md` (Unreleased)
- Test: `tests/test_lsp.py` (rows), `tests/test_docs.py`, full suite

- [ ] **Step 1: Write the failing test**: `app._plugin_rows(p)` contains `("runs fake", "<python> <fake> --log ...")`; after a failed start, the detail rows contain the `Executable not found` text.
- [ ] **Step 2: Run** → FAIL. **Step 3:** implement rows and write the docs. **Step 4:** run `tests/test_lsp.py`, `tests/test_docs.py`, then the whole suite (every `tests/test_*.py`, as CI) → all pass.
- [ ] **Step 5: By hand** - throwaway home with `CLAUDE_COMPAT` on, the installed `rust-analyzer-lsp` plugin enabled and trusted, a `cargo new` project; through `tests/fakes/fake_ollama.py` scripted to `edit_file` a type error into `src/main.rs` and then call `lsp` `hover` (tmux on a private socket, `.claude/CLAUDE.md`). Expect the `[Diagnostics] Found ...` line in the tool result and a hover answer. Record what was seen in the commit body.
- [ ] **Step 6: Commit** `feat(lsp): show language servers in /plugin and document them`.
