# Elapsed time, a jina reader for `get_url`, and moving `~/.aetheris` - design (short)

Three small changes asked for together and approved in conversation
(2026-12-17). Each is independent.

## 1. How long a tool has been running

**Intent.** While a tool runs, the spinner says what kind of work it is and on
what, but not for how long; and an approval question stops it for good, so the
slow part after approval shows nothing.

**Design.**
- The spinner line reads `●●○○ Running (12s)  npm test`, the time counted from
  when the tool started; shown from 1 s, `(1m 05s)` past a minute.
- For a call that can move to the background (`run_cmd` in the foreground,
  `mcp__*`, `search_web`, `get_url`, `call_api`, when `background.movable()`),
  the line ends `· Ctrl+B to background`.
- After an approval question is answered yes, the spinner comes back, the
  time counted from the answer (changed while building: counted from the
  tool's start, a 3 s command read 9 s after a 6 s wait at the question).
- A call that moved: its result block ends `╰─ running in background (b3)`
  instead of `╰─ done`.

**Approaches.** Only one sensible way: the spinner (`toolspin`) is the one
place a running tool is drawn.

## 2. `get_url` through r.jina.ai

**Intent.** Cleaner page text: markdown rather than stripped HTML.

**Design.**
- Setting `GET_URL_READER`: `direct` (default) or `jina`. Default off because
  it sends every fetched URL to a third party; `/set GET_URL_READER jina` turns
  it on and it stays on.
- With `jina`: `GET https://r.jina.ai/<url>` with `X-Respond-With: markdown`,
  and `Authorization: Bearer $JINA_API_KEY` when that variable is set. Any
  failure (status, network, rate limit) falls back to the direct fetch.
- The public-address check (`netguard.refusal`) still runs on the URL first:
  nothing the direct fetch would refuse is handed to jina.

**Approaches.** A setting (chosen by the person) over a separate tool, which
the model would have to choose correctly, or an automatic fallback only,
which would not give markdown for ordinary pages.

## 3. `/backup` and `/restore`

(Named `/export`/`/import` when approved; `/export` already writes the
conversation out, and an existing command keeps its meaning - CHANGELOG
Compatibility - so these are `/backup` and `/restore`.)

**Intent.** Move one's Aetheris setup to another PC easily, choosing what goes.

**Design.**
- `/backup [file]` and `/restore <file>`; both show a checklist of the parts
  (`picker.checklist`), and only what is checked is written or read. Default
  file `aetheris-backup-<date>.zip` in the working directory.
- Parts: settings (`settings.json`), providers and models without keys
  (`providers.json`), API keys, MCP servers (`mcp.json`), MCP login tokens
  (`mcp-oauth.json`), permissions (`permissions.json`), hooks (`hooks.json`),
  memory (`memory.json`, `notes/`), skills (`skills/`), custom commands
  (`commands/`), plugins (`plugins.json`), sessions (`sessions/`), input
  history (`history`).
- Not offered: `checkpoints/`, `trusted-configs.json`, `worktrees/`, `vm/`,
  sandbox and channel state, `update.json`, `accepted-terms.json` - tied to
  this machine's paths or meaningless elsewhere.
- **Secrets (approach A, the person's choice).** API keys and MCP tokens go
  into the zip in plain text. When either is checked, export first warns
  ("this file will hold your API keys / MCP tokens in plain text; keep it
  private and delete it after importing") and asks for a second, separate yes;
  only then is the file written, owner-only (0600) from its creation. A no
  leaves no file.
- API keys are read from where they live (the keyring or `providers.json`)
  and, on import, saved through `providers.save_state`, so they land in the
  new machine's keyring where it has one.
- Import: a part that already exists asks before it is replaced (one question
  per part); directories are merged file by file. The zip's entries are
  checked: only the known part names are read, and no path may leave the home
  (no `..`, no absolute paths).

**Approaches.** A (plain text, warned twice, 0600 - chosen) over B (password
encryption, which needs the `cryptography` package as a new optional
dependency).
