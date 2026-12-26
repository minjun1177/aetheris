# Sidebar sections of one's own, `/restart`, `/changelog` - design

Date: 2026-12-26. Status: approved in conversation. Items marked **(call)**
were decided by the author, not the user. Follows
[sidebar sections](2026-12-26-sidebar-sections-design.md).

## 1. Sections of one's own

In `sidebar.json`, beside the list that says which sections show:

```json
{
  "SIDEBAR_SECTIONS": ["note", "todo", "log", "weather"],
  "SIDEBAR_CUSTOM": {
    "note": {"text": "1.6.0 by Friday"},
    "log": {"file": "build.log", "from": "end", "lines": 5},
    "weather": {"command": "curl -s 'wttr.in/Seoul?format=3'", "every": 600}
  }
}
```

* One kind per section: `text` as written, `file`, or `command`.
* `lines` (10) is how many are shown, and `from` (`start` or `end`) which end
  they are taken from. The user asked for both for files; they work for all
  three, since the cut is the same **(call)**.
* `every` is the seconds between looks: 10 for a command, 2 for a file
  **(call)**.
* A relative `file` is looked for in the folder the session works in, so
  `TODO.md` is each project's own. One that is not there hides the section, as
  does an empty output. A link in the project that leads out of its folder is
  not followed: a clone could put a private key on a shared screen.
* A command gets the session as JSON on stdin, as `STATUS_LINE_COMMAND` does,
  and 10 seconds **(call: 2 was proposed; it runs beside the prompt, and a
  slow web service is what people will put there)**. What fails is said in one
  line in its place and tried again within 30 seconds **(call)**.
* Nothing is read or run while drawing: files and commands are looked at on a
  thread, and the panel draws what the last look found. At most 64 KB of either
  is read, so an endless output or a huge log costs nothing.
* Colours and other escapes are taken out **(call)**.
* A wrong entry is said at start-up and in its own section; the others and the
  order stay.
* `/set` cannot write these: a command is too long for one line.

Approaches: a folder of scripts (`~/.aetheris/sidebar/`) was the first idea. It
needs a second place to edit, and on Windows a way to run each script. Python
code inside the program could hang or break it; a URL kind is `curl`; MCP tools
would be called on a timer with nobody asked. Only the home's file is read: a
command from a cloned repository must not run.

## 2. `/restart`

Saves, leaves as `/exit` does, and starts again in the same terminal with the
same conversation. For `sidebar.json` after an edit, and for `/update`, which
only takes effect at the next start.

* The options the program was started with are kept; `-c` and `--resume`
  become this session.
* What was changed for this session only goes along, in an environment
  variable read once: the switches (approvals turned back on must not be off
  again), the provider and model in use, the added folders, the persona and
  title, and what `/undo` and `/diff` count from.
* Asked first when something would be lost: running jobs, open shells, `/loop`
  and `/schedule` tasks, the remote's link, or a conversation that is not being
  saved or could not be.
* Not from the phone, as `/exit`.
* Linux and macOS replace the process. Windows cannot, so there the old one
  waits for the new one and passes on its exit code **(call)**.

## 3. `/changelog`

The changelog from the top down to the version that is running, in the viewer
when it is long. An installed copy does not carry `CHANGELOG.md`, so it is
fetched from GitHub, which also shows what an update would bring; a git
checkout reads its own file.

Approach not taken: shipping the file in the package. It works offline, but
cannot tell what is in a version not installed yet.
