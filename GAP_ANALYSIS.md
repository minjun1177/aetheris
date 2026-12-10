# Gap Analysis: Aetheris vs. Claude Code and opencode

Where Aetheris differs from other agent harnesses: what they have that it does
not, and what shares a name but behaves differently. Written 2026-12-10.
Hooks and opencode were checked against current docs (Context7); opencode v2
no longer runs language servers, so LSP is compared with Claude Code only.

---

## Same name or similar, different behaviour

| Area | Claude Code / opencode | Aetheris | Where |
| :--- | :--- | :--- | :--- |
| Tool history | Provider-native `tool_use`/`tool_result` blocks with ids | Native calls are stored as `<tool_call>` text, results as `role: user` text | `ARCHITECTURE.md` §2-3 |
| `auto` mode | Claude Code's auto mode runs a classifier per action | Nothing asks: Claude Code's `bypassPermissions` | `docs/slash-commands.md` `/mode` |
| `/rewind` | Restores code, conversation, or both | Conversation only, last 20, this run only; files via `/undo` one commit at a time | `aetheris/rewind.py` |
| Typing during a turn | Queued and delivered to the running turn | Put back into the next prompt box | `aetheris/tui.py` type-ahead |
| Tool execution | Read-only tools and sub-agents run in parallel, sub-agents in the background too | One reply's calls run one after another; `spawn_agent` blocks | `aetheris/llm_client.py` tool loop |
| Large output | Saved to a file, path handed back | `run_cmd` keeps the newest 6000 chars | `config.CMD_OUTPUT_CHARS` |
| Web fetch | Takes a prompt; a small model extracts the answer | `get_url(url)` returns the whole cleaned text | `toolspec.py` |
| Instructions files | `@import`, `CLAUDE.local.md`, `.claude/CLAUDE.md`, lazy per-subdirectory loading | First matching name per directory only, 20k chars, none of those | `systemprompt.py` |
| Usage | Dollar cost estimate | Tokens only | `/usage` |

## Missing

| Feature | Elsewhere | Aetheris |
| :--- | :--- | :--- |
| Editor / IDE integration | Claude Code VS Code & JetBrains; `opencode acp` | None (`/remote` web page only) |
| Server / SDK mode | opencode HTTP server + client; Claude Agent SDK | `-p` headless and `stream-json` only |
| Hook events | ~30 in Claude Code (`PermissionRequest`, `PostToolUseFailure`, `SubagentStart`, `PostCompact`, `FileChanged`, ...) | 9 |
| Hook handler types | `command`, `http`, `mcp_tool`, `prompt`, `agent` | `command` only |
| Headless flags | `--model`, `--max-turns`, `--allowedTools`, `--append-system-prompt`, `--permission-mode`, `--input-format stream-json` | None of these |
| Command frontmatter | `model`, `allowed-tools`, `argument-hint`, `` !`cmd` `` | `description` only (`` !`cmd` `` left out on purpose) |
| Plugin marketplace | `/plugin marketplace add`, `/plugin install` | Reads installed plugins and local folders only |
| Formatter after edit | opencode `formatter: true` | Hooks only |
| LSP tool | Claude Code | Tree-sitter symbol index; no type-aware diagnostics |
| PDF reading | Claude Code Read | None |
| Compose in `$EDITOR` | Claude Code Ctrl+G, opencode `/editor` | None |
| Main session in a worktree | Claude Code | Sub-agents only |
| Serve as an MCP server | `claude mcp serve` | None |
| Keybindings / themes | Configurable | Fixed |

## Other findings

- Hook matchers use `re.fullmatch`; Claude Code matches partially. Stop hooks
  run `STOP_LIMIT + 1` times. A banner line before a hook's JSON fails open
  (all in `TODO.md`).
- `multi_edit` has no hunk choice; the MCP `sse` transport sends no OAuth token
  (`TODO.md`).
- Measured on Ollama earlier: gemma4 over the text protocol failed 3 turns in
  10, and unexecuted tool-call markup leaked into final answers.

## Aetheris only

Agent Channel, hashline edits, auto-verify, deepthink, `/tdd`, phone remote
approvals, text tool protocol with JSON repair, `run_python` scratch process,
keyless multi-source web search.

---

## Priority

1. [x] Sub-agents in parallel (several in one reply) and in the background (`background`); read-only local tools stay sequential - they are fast, and their approvals and spinner are not thread-safe
2. [x] Structured tool history for native providers - OpenAI and Ollama only, rebuilt on the way out. Anthropic and Gemini stay text: a tool call sent back there must carry signed reasoning (thinking blocks, which current Claude models always produce; Gemini 3 thought signatures) or the request is refused with 400, and the history does not keep it
3. [x] `/rewind` that restores files together with the conversation (asked after the turns are chosen)
4. [x] Deliver what is typed during a turn to that turn (Enter queues it; read before the next step, or sent as the next prompt)

## Second round

1. [x] Hook matchers: Claude Code's rule - names alone are an exact list, anything else an unanchored regex (the earlier note that Claude Code matches `Edit` to `MultiEdit` was wrong)
2. [x] Run flags: `--model`, `--max-turns`, `--allowedTools`, `--disallowedTools`, `--append-system-prompt`
3. [x] A trimmed command output is saved whole in the session's scratch dir, readable without asking
4. [x] `.claude/CLAUDE.md`, `CLAUDE.local.md` and `@path` imports (project files import from inside the project only)
5. [x] Hook events `PostToolUseFailure`, `PermissionRequest`, `SubagentStart` (`PermissionRequest` ignores `updatedInput`/`updatedPermissions`)
