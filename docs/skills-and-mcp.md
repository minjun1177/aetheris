# Skills and MCP Servers

[← README](../README.md)

## Skills

A skill is an instruction pack stored on disk that the model pulls in only when
it is relevant. This keeps the system prompt small no matter how many skills
exist: only `name` and `description` are always loaded, and the body arrives
when the model calls `use_skill`.

```
skills/
  git-commit/
    SKILL.md          <- required
    types.md          <- optional bundled files, listed with absolute paths
  quick-skill.md      <- one-file skill
```

Skills are searched in `./skills/` first, then `~/.aetheris/skills/`; the first
match on a name wins, so a project skill overrides a personal one.

**A skill is also a slash command**, as in Claude Code: `/git-commit` sends its
instructions as your message, and what you type after the name goes with them
as `ARGUMENTS:` - `/git-commit staged only`. A plugin's skill is
`/<plugin>:<skill>`, such as `/ponytail:ponytail off`. A command file of the
same name wins; `/skill <name>` still loads one without sending anything.

`SKILL.md` opens with YAML frontmatter:

```markdown
---
name: git-commit
description: Use when the user asks for a commit message. Triggers on "commit", "커밋".
allowed-tools: git_status, git_diff, run_cmd
---

Instructions in plain markdown.
```

- `name` — optional; the folder or file name is used when it is missing.
- `description` — the only thing the model sees before loading, so write it as
  *when to use this* and include the words a user would actually type.
- `allowed-tools` — optional; shown to the model as the tool set the skill
  expects. Advisory, not enforced by the harness.

Two skills ship with the repo: `git-commit` and `code-review`. See
`skills/README.md` for the full format reference.

They are *in the repository*, not in the installed package - skills are looked
for in the working directory and in `~/.aetheris/skills/`, never next to the
code, so that a project's own skills win and an install cannot quietly add
instructions you did not write. From a `pip install`, copy the two you want:

```bash
git clone https://github.com/minjun1177/aetheris
cp -r aetheris/skills/* ~/.aetheris/skills/
```

---

## Your Own Commands

A request you type often becomes a slash command once it is saved as a file.
**The file name is the command**: a file named `review` with the markdown extension is `/review`.

| Directory | Scope |
| :--- | :--- |
| `~/.aetheris/commands/` | Yours, in every project |
| `.aetheris/commands/` in the project | The project's. It wins over one of yours with the same name |

```markdown
---
description: Review the staged diff against our checklist
---
Review `git diff --cached`. Focus on $ARGUMENTS. Report problems as a list,
most serious first, and change nothing.
```

| In the file | Becomes |
| :--- | :--- |
| `$ARGUMENTS` | Everything typed after the name: `/review error handling` |
| `$1` ... `$9` | One word of it each |
| Neither | What was typed is added at the end |

- The body is sent as your message, so the model's tool calls go through the
  usual approval prompts and rules. **Nothing in a command file runs by itself**,
  which is why a project's commands need no trust prompt.
- A file named after a built-in command, such as `help`, is ignored.
  `/commands` lists your commands and any file that was skipped.
- Typing `/` offers them in the menu with their description, and
  `aetheris -p "/review"` works too.

---

## Plugins

A plugin is a folder with `.claude-plugin/plugin.json` (`name`, `version`) and, optionally, `skills/`, `commands/`, `agents/`, `hooks/hooks.json` and `.mcp.json`. Each of those is added after your own: skills, commands, agents, hooks and MCP servers work as if they were in the usual places. `hooks` and `mcpServers` in `plugin.json` may name more `.json` files inside the plugin's folder, read along with the default ones as Claude Code does; an inline object or an `.mcpb` bundle there is not read, and `/plugin` and the trust screen say so. `${CLAUDE_PLUGIN_ROOT}` is the plugin's folder in its hook commands and MCP configs. A plugin command whose name is already taken is called `/<plugin>:<command>`. A Claude Code plugin installed without a `plugin.json` - all of Claude Code's own `*-lsp` plugins - has its marketplace entry as its manifest, as in Claude Code; that `marketplace.json` is then protected from tools like the plugin's folder. With a `plugin.json`, the entry's `skills`, `commands` and `agents` are added to it, unless the entry says `"strict": false` - then components in both are a problem, as Claude Code refuses them.

The manifest may name where its parts are, with Claude Code's rules: `skills` adds folders to `skills/` (each a folder of skill folders, or one skill's own folder); `commands` replaces `commands/` with `.md` files or folders of them; `agents` replaces `agents/` with `.md` files. Every path starts with `./` and stays inside the plugin's folder. A path that breaks a rule, or a `commands` table, is not used, and `/plugin` says why.

### Language servers

A plugin may declare language servers in Claude Code's format - `.lsp.json` at its root, or `lspServers` in `plugin.json` as a `.json` path, an inline map or an array of either (all of Claude Code's own `*-lsp` plugins use an inline map). `.lsp.json` is read first, then each entry in order, and a later server of the same name replaces an earlier one. Each server is checked as Claude Code checks it: `command` and `extensionToLanguage` are required, and a field it does not know fails that server, which `/plugin` shows as a problem. `${CLAUDE_PLUGIN_ROOT}`, `${CLAUDE_PLUGIN_DATA}` (a folder under `~/.aetheris/plugin-data/`) and `${CLAUDE_PROJECT_DIR}` are filled in `command`, `args`, `env` and `workspaceFolder`, and set in the server's environment; the provider API keys are not.

A server starts the first time a tool writes a file with one of its extensions, or `lsp` is called on one, from `PATH` - you install the binary. A missing one shows under the plugin in `/plugin` as `Executable not found in $PATH: "<binary>"` and is tried again on the next such file. Then:

- **After each edit**, as in Claude Code, the write is not held up. The server's new findings - errors, warnings, information and hints, in the file edited and in any other file the change affected, marked `(elsewhere)` - reach the model before its next request: once all of the reply's tool calls have run, waiting up to `LSP_DIAGNOSTICS_WAIT` seconds, or before your next message if they come later (a cold rust-analyzer indexes first). They read as Claude Code words them: `main.rs:` then `✘ [Line 6:14] cannot multiply ... [E0277] (rustc)`. Files no server handles, files whose server cannot start (or dies before it reports), and every file a sub-agent writes get the linter as before, in the tool's result; `"diagnostics": false` in a server's config turns this off for it.
- **The `lsp` tool** looks symbols up through the server ([tools.md](tools.md)), and answers as Claude Code's `LSP` tool does - `Defined in src/shapes.rs:9:8`, references grouped by file, and an empty answer that says why it may be empty. References and symbol searches leave out files git ignores, and say how many. A call waiting on a server that is starting or indexing moves to the background on `Ctrl+B` and stops on `Ctrl+C`, as other slow calls do.

With `SANDBOX` on, a server runs in the sandbox, as the linter it stands in for does - rust-analyzer runs the project's build scripts. A file in Aetheris's own folders (`~/.aetheris`, the sandbox's scratch folder) is never opened in a server, as Claude Code keeps its servers out of its scratchpad. A sub-agent working in its own worktree gets servers rooted there, stopped once the worktree is gone.

`requestTimeout` (default 60 s), `startupTimeout`, `restartOnCrash` (default on), `maxRestarts` (default 3) and `shutdownTimeout` work as in Claude Code, except that on quit a server without `shutdownTimeout` gets 5 seconds rather than 60. Two plugins claiming one extension: the first keeps it, and `/plugin` names the other as shadowed. `socket` transport is accepted and run over stdio, as Claude Code does.

Three sources:

- **Installed here**: `/plugin install`, from a marketplace or the plugin directory (below), kept in `~/.aetheris/plugins/installed_plugins.json`.
- **Claude Code's installed plugins** (`CLAUDE_COMPAT` on): `~/.claude/plugins/installed_plugins.json`, for entries enabled in `enabledPlugins` of `~/.claude/settings.json` or the project's `.claude/settings.json` / `settings.local.json`, with scope `user`, or `project`/`local` for this project. A project's file that turns off a plugin you have on does so only once you trust it: a clone could otherwise switch off a guard. You are asked at start-up. Aetheris never writes these files.
- **Your own folders**: `/plugin add <dir>`, kept in `~/.aetheris/plugins.json`.

### Marketplaces

A marketplace is Claude Code's catalog: a `.claude-plugin/marketplace.json` in a git repository, a folder, or one file at an https address.

| Command | What it does |
| :--- | :--- |
| `/plugin marketplace add <source>` | `owner/repo[@ref]` (GitHub), a git URL (`#ref` for a branch, tag or sha), an https URL of a `marketplace.json`, or a folder |
| `/plugin marketplace [list]` | The marketplaces added here, and with `CLAUDE_COMPAT` Claude Code's (read, never written) |
| `/plugin marketplace update [name]` | Fetch it again (all of yours with no name) |
| `/plugin marketplace remove <name>` | Forget it, and uninstall what came from it |
| `/plugin search <text>` | Name, description and category in every marketplace, then the plugin directory |
| `/plugin install <name>[@<marketplace>]` | Fetch and install it; the marketplace may be left out when only one lists it |
| `/plugin update [name]` | Install a newer version, if the marketplace or directory has one |
| `/plugin uninstall <name>` | Forget it and delete its copy (`/plugin remove` does the same) |

At a terminal, `/plugin` on its own opens all of this as Claude Code's plugin screen does: **Discover** lists every plugin of every marketplace (`✓ installed` where it is), **Directory** the plugin directory below, **Installed** every plugin and its state, **Marketplaces** yours and Claude Code's with a row to add one, **Errors** everything that is not working - a plugin's problem, what its manifest names that is not used, a language server that is not valid, a marketplace that cannot be read, the directory. A directory that cannot be read is marked `!` on its tab, and its first row says why; Enter on it tries again. ←→ or Tab move between tabs and typing searches the one shown; Enter opens a row - its details, then Install, Update, Uninstall, Turn on/off, or for a marketplace Show its plugins, Update, Remove - and Esc closes. The commands above do the same from the prompt, a script or the remote.

A plugin's `source` may be a `./path` in the marketplace (a bare name is looked for under `metadata.pluginRoot`), or `github`, `url` or `git-subdir` - a git repository, fetched at its pinned `sha` (else its `ref`) with only that commit and, for a sub-folder, only that part of the tree. `command` (it runs a program to make the plugin), `npm` and `archive` sources are not fetched, and `install` says so. Old names in `renames` lead to the new one.

A copy goes to `~/.aetheris/plugins/cache/<marketplace>/<name>/<version>/`, without `.git` and without any link that leads out of it; the version is `plugin.json`'s, else the entry's, else the commit's first 12 characters, as in Claude Code. As there, a newer commit under the same version leaves the copy here as it is until the version changes - it is also the copy you said yes to, since trust is by name, version and folder. A plugin from a marketplace on this machine (a folder) is used where it is. Nothing of a plugin runs until you say yes: installing shows it and asks, and a new version is asked about again. Marketplace and plugin names are checked before they become folders, a `..` in any path is refused, and an Anthropic marketplace's name (`claude-plugins-official` and the others Claude Code keeps) is accepted only from `github.com/anthropics/`. git does the fetching, with the fetched repository's hooks off and no password prompt.

### The plugin directory (unofficial)

The list behind claude.ai/plugins - about seven thousand plugins and connectors - comes from `https://api.anthropic.com/api/directory/plugins`. **That is not a documented or public API**: it may change or stop working at any time. So the first `/plugin` screen, `/plugin search` or `/plugin install` that would use it warns you of that, and that what you search for goes to Anthropic, and asks `y`/`n`; the answer is kept in `~/.aetheris/plugins/directory.json` (no answer at all keeps nothing, and asks again next time), and `/plugin directory on|off` changes it - `on` shows the warning and asks again. Off, only your marketplaces are searched. The whole list is read a thousand at a time and kept for a day in `~/.aetheris/plugins/directory-cache.json`, so the Directory tab searches as you type; when the API fails, the kept copy is shown and says how old it is.

Search results give each listing's name (`owner/repo` for most), kind, and who stands behind it: `anthropic`, `partner` or `community`, and whether it was reviewed - most community plugins were not. `/plugin install <name>` then:

- a **plugin repository** is fetched at the commit the directory lists, and installed as `<name>@anthropic-plugin-directory` - shown and asked about like any other;
- a **connector** (a remote MCP server) has its fixed `https` address shown and, once you say yes, added to `~/.aetheris/mcp.json`; `/mcp login <name>` signs in. One whose address you supply is named, not guessed.

**Claude Code's own skills and MCP servers** (`CLAUDE_COMPAT` on) are followed
too: skills in `~/.claude/skills` and the project's `.claude/skills`, and
servers added with `claude mcp add` - the user-scope ones in `~/.claude.json`
and the local-scope ones it keeps for this folder. (A project's `.mcp.json` is
read already, as Aetheris's own.) Each new one is a row in the same start-up
checklist, so one added in Claude Code is asked about the next time Aetheris
starts; a server whose command changed, or a skill whose text changed (a `git
pull` can rewrite one that came with a clone), is asked about again, and the
checklist shows a skill's instructions as well as its description. A server
that an Aetheris file already defines under that name is not asked about at
all. Another project's skills and local-scope servers are left alone when
Aetheris starts elsewhere, and nothing is decided from a `~/.claude.json` that
could not be read. A "no"
is kept: `/skills enable <name>` or `/mcp enable <name>` changes it later, and
`/skills disable <name>` takes a skill away again. When Claude Code no longer has
one you were using, start-up says so once in a line, and it is gone here too.

A plugin runs hooks and starts MCP servers, so **nothing of it is used until you say yes**. The first time one is seen, or its version or folder changes, Aetheris shows its hook commands and MCP servers and asks once (an update as `17.20.7 → 17.20.9`, and whether it starts the same commands as the version before) - one
checklist row each, beside any project file still to be trusted; the answer is kept in `trusted-configs.json`. Since 1.4 the folder is part of what is remembered, so a plugin trusted under 1.3 is asked about once more; one you refused stays refused. `/plugin enable|disable <name>` changes it later; when two plugins share a name, name one installed here as `<name>@<market>`, or choose it in `/plugin`'s Installed tab. Uninstalling one forgets its answer, so installing it again asks again. A plugin whose folder has gone is skipped quietly; `/plugin` and `/doctor` list it as a problem.

## MCP Servers

[MCP](https://modelcontextprotocol.io) is the standard way to hand an assistant
tools it did not ship with - a filesystem browser, a database, an issue tracker.
Declare a server once and its tools appear alongside the built-in ones.

### Declaring a server

Servers are read from `./.mcp.json` first, then `~/.aetheris/mcp.json`; a
project entry wins over a personal one with the same name. Copy
`.mcp.json.example` to get started.

A project's `.mcp.json` is used only once you have trusted it: at startup its
servers and the commands they run are shown, and you check it in the trust
checklist (or answer `Trust this file? [y/n]` where no checklist can be shown). A yes is remembered (against the file's contents, so
an edit is asked about again); a no means none of its servers start this
session. See [Tool Permissions](permissions.md) for the details.

```json
{
  "mcpServers": {
    "filesystem": {
      "command": "npx",
      "args": ["-y", "@modelcontextprotocol/server-filesystem", "D:/work"]
    },
    "github": {
      "type": "http",
      "url": "https://api.githubcopilot.com/mcp/",
      "headers": {"Authorization": "Bearer ${GITHUB_TOKEN}"}
    }
  }
}
```

| Key | Meaning |
| :--- | :--- |
| `command`, `args`, `env`, `cwd` | Start a local server over **stdio**. |
| `url`, `headers` | Talk to a remote server over **streamable HTTP**. |
| `type` | `stdio`, `http`, or `sse` for the deprecated HTTP+SSE transport. Inferred from `command`/`url` when omitted. |
| `disabled` | `true` keeps the entry but does not start it. |
| `timeout` | Seconds to wait for a tool call from this server. |
| `autoApprove` | Tool names on this server that may run without an approval prompt. |
| `trust` | `true` auto-approves every tool on this server. |
| `oauth` | For an HTTP server that needs a login: `client_id` (and `client_secret`) if you registered a client yourself, `scope`, and `redirect_port` when the client allows only one. All optional. |

`${VAR}` and `${env:VAR}` anywhere in a server entry are replaced with the
matching environment variable, so tokens stay out of the file.

**Servers that take an API key.** Put `${user_config.NAME}` where the key
goes, and type it in once with `/mcp login <name>`:

```json
"attacca": {
  "type": "http",
  "url": "https://attacca.cc/api/v1/mcp",
  "headers": {"Authorization": "Bearer ${user_config.attacca_token}"}
}
```

Until it is given, the server shows as failed with `needs attacca_token - run
/mcp login attacca`. The key is asked at the keyboard only (never over the
remote link) and shown as `****` as you type, stored with the OAuth tokens in
`~/.aetheris/mcp-oauth.json` against the server's name and the file that
defines it, hidden from tool output, and filled in only when connecting, so it
never appears in `/mcp`. `/mcp logout <name>` forgets it, even after the
`${user_config.*}` has been taken out of the entry. A server that still
answers 401 once its keys are in goes on to the OAuth login below in the same
`/mcp login`. A name that
says where or who rather than what proves it - ending in `url`, `host`,
`endpoint`, `base`, `region`, `user`, `id` and the like - is not a secret: it
is typed in the clear and not hidden from tool output, so
`${user_config.server_url}` works too. Every other name is treated as a key.

**Servers that need a login.** An HTTP server that answers 401 shows as
failed with `needs a login - run /mcp login <name>`. `/mcp login <name>`
finds its authorization server from its published metadata, registers a
client there if no `oauth.client_id` is given, and opens the login page in
your browser (the address is printed too); the page comes back to a one-shot
listener on 127.0.0.1. Over SSH, or with no display, no browser is started:
open the printed address on your own computer, log in, and paste the address
the browser ends on (a 127.0.0.1 page that does not load) at the `address ›`
prompt. PKCE is required - a server that does not offer it is
refused - and so is https: the server, its metadata and its authorization
server must all be https (or on this machine), no redirect is followed while
looking them up, and a `resource_metadata` address in the 401 is used only on
the server's own origin. Tokens and a client secret are kept in
`~/.aetheris/mcp-oauth.json` (owner-only, never readable by a tool, hidden
from tool output), never sent over plain http, and refreshed when they expire.
An `sse` server's `endpoint` event must name an address on its own origin.
`/mcp logout <name>` forgets them. A server with its own `Authorization`
header is left alone.

### How it behaves

Every enabled server is started when the app launches, in parallel and in the
background: the prompt opens at once, and the sidebar shows each server as
`connecting` until it is up. The first message (or `/mcp`) waits for any that
are still starting - `Ctrl+C` skips them. Their tools are fetched and written
into the system prompt as `mcp__<server>__<tool>`, with each tool's JSON
Schema flattened into the same parameter list the built-in tools use. A server
that fails to start is reported, above the open prompt, and skipped - the app
runs without it. (With Attacca driving the turns, the link is made once the
servers are up, so Attacca's first announcement lists them.) Server-declared `instructions` are passed through to the model, and
`readOnlyHint` / `destructiveHint` annotations are surfaced in the tool
description.

Calls go through the same approval prompt as `run_cmd` and file edits, so
nothing runs on an attached server without a `y` - unless `/automode on`,
`autoApprove`, or `trust` says otherwise.

### Big servers are announced, not described

A server's tools are written out in full on **every request** - into the system
prompt over the text protocol, into the request's own `tools` field over a
native one. Measured against a real `@playwright/mcp` server with 24 tools:

| | tokens, every request |
| :--- | ---: |
| in the system prompt (text protocol) | 3,549 |
| in the `tools` field (native) | 4,637 |
| **its name and its tools' names** | **130** |

That is paid whether or not the conversation has anything to do with a browser,
and attaching three such servers spends most of a 65,536 context on tool
descriptions nobody asked for.

So a server with `MCP_LAZY_MIN_TOOLS` tools or more (6 by default) is
*announced* rather than described:

```
### MCP SERVERS (attached, tools not yet loaded):
- playwright (24 tools): browser_close, browser_resize, browser_navigate,
  browser_click, browser_type, browser_snapshot, browser_evaluate, …
```

Names only - a name is what tells the model whether a server does the thing it
wants. When it decides it does, `use_mcp_server("playwright")` hands over the
parameters, and from then on those tools are in the list like any other. It is
the shape `use_skill` already has, for the same reason: the prompt should carry
what is needed to *choose*, not everything that might be used.

Three things keep it from being a trap:

**Loading is about what the model is shown, never about what it may do.** A
call to an unloaded server's tool still resolves and still runs - a context
optimisation must not be able to break a call. And calling one loads that
server, so the *next* call is not a guess. (Over a native interface a provider
cannot emit a call whose schema it was never given; that is a protocol limit
rather than a rule here, and it is what the announcement exists to work
around.)

**A load that the compressor dropped is a load that ended.** The loaded set is
read back out of the conversation, exactly as `LOADED_SKILLS` is, so the model
is never told a server is "already loaded" after the message carrying its tools
was pruned away.

**A small server is not worth a round trip.** Below `MCP_LAZY_MIN_TOOLS` the
announcement costs about what the schemas cost, so those servers are shown
outright. `MCP_LAZY_TOOLS = False` restores the old behaviour exactly.

**A long call goes on in the background.** An MCP call still running after
`AUTO_BACKGROUND_SECONDS` (30), or when you press Ctrl+B while it runs, becomes
a background job (`b3`): the model is told so, the turn goes on, and you can
ask for something else. The result arrives when the call ends, the same way a
background command's does; `/tasks`, `read_background` and `end_process` work
on it. Once moved it may run for `MCP_BACKGROUND_TIMEOUT` (an hour) rather
than `MCP_CALL_TIMEOUT`. Stopping it sends the server `notifications/cancelled`
for that request - a server that ignores it keeps working on its side.

Tuning knobs live in `config.py`: `MCP_ENABLED`, `MCP_LAZY_TOOLS`,
`MCP_LAZY_MIN_TOOLS`, `MCP_STARTUP_TIMEOUT`,
`MCP_CALL_TIMEOUT`, `MCP_BACKGROUND_TIMEOUT`, `MCP_HTTP_TIMEOUT`, `MCP_RESULT_CHARS`,
`MCP_MAX_TOOLS_PER_SERVER`, `MCP_TRUSTED_SERVERS`, `MCP_DISABLED`, and
`MCP_AUTO_APPROVE_READONLY`.

### Inspecting and controlling

`/mcp` shows every configured server, its transport, what it exposes, and a
failure in a few words (`401`, `timeout`); `/mcp <name>` shows one server in
full, with the whole reason a server failed. `/mcp tools` expands the tool list, `/mcp resources`
lists readable resources, `/mcp disable <name>` keeps a server off from then
on (its name goes into `MCP_DISABLED`; its own file is not touched) and
`/mcp enable <name>` brings it back, `/mcp reload` re-reads the config files and
reconnects, and `/mcp prompt <server> <name> key=value` runs a prompt template
the server offers as your next message.

A server that answers without a login but publishes OAuth protected resource
metadata (Google's do: they list their tools to anyone and refuse each call
with a 401) is shown as connected but **not signed in**, in `/mcp` and the
sidebar, until `/mcp login <name>` stores a login for it.

The protocol client is a self-contained JSON-RPC implementation in
`mcp_client.py` - no SDK dependency, and no new packages to install.
