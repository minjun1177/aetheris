# Sidebar sections: order and on/off - design

Date: 2026-12-26. Status: approach settled in conversation, design awaiting
approval. Items marked **(call)** were decided by the author, not the user.

## Intent

What the sidebar shows, and in which order, is fixed in `sidebar.lines()`. The
person using it should decide both. Order is not only taste: a panel too short
for everything loses its last sections first, so a long todo list pushes the
MCP servers and the changed files off the screen, whoever needs them.

Later, people should be able to add sections of their own. That is a second
step; this one must not have to be undone for it.

## Behaviour

One new setting, a list. Its order is the order on screen; a section left out
is off.

```
/set SIDEBAR_SECTIONS todo,mcp,context     these three, in this order
/set SIDEBAR_SECTIONS default              all of them, as today
```

| Name | Section |
| :--- | :--- |
| `context` | Context use |
| `todo` | Todo list |
| `agents` | Sub-agents at work |
| `jobs` | Background jobs and live shells |
| `mcp` | MCP servers |
| `files` | Changed files |

* The default is the table's order, which is today's: nobody who does not
  touch the setting sees a change.
* A section still shows only while it has something to show, as today.
* The title and model stay at the top, the folder and branch at the bottom.
  They are the panel's frame, not sections **(call)**.
* A change shows within a second, without a restart, and is kept in
  `settings.json` like any other setting.
* An unknown name is refused, and the message lists the names that exist.
  Upper case is accepted, and a name given twice counts once **(call)**.
* In a hand-edited `settings.json` a bad list is skipped and named at
  start-up, which is what already happens to any bad value.

## Approaches

* **A. One ordered list setting (chosen).** Order and on/off in one value;
  `/set` already parses, saves and resets lists. The names have to be typed,
  and a section added in a later version does not appear for someone who has
  set their own list.
* **B. A `/sidebar` screen to toggle and move rows.** The easiest to use, but
  no screen here reorders rows yet, and it needs a setting to save to. It can
  be added over A.
* **C. A layout file, `~/.aetheris/sidebar.json`.** Room for options and
  commands per section, but a new format and its validation before anyone
  makes sections of their own.

Moving the whole panel to the left was not asked for and is not planned.

## What it touches

* `config.py`: the setting, and `parse_setting`, which checks a list against
  its allowed names.
* `sidebar.py`: `lines()` draws the sections the setting names. Context, todo
  and sub-agents, written inline today, become functions like the other three.
* Tests: `test_sidebar.py` (order, a section left out, which one a short panel
  cuts), `test_settings.py` (unknown name, repeated name, upper case).
* Docs: `docs/configuration.md`, `CHANGELOG.md`.

A setting name is public once it is released (`CHANGELOG.md`, Compatibility),
so `SIDEBAR_SECTIONS` and the six section names are meant to stay.

## Not in this step

* Sections people make themselves. The intended way in: a script in
  `~/.aetheris/sidebar/`, its name written in the same list, run off the
  prompt's thread as `STATUS_LINE_COMMAND` is. Only from the home folder: a
  script that comes with a cloned repository must not run by itself **(call)**.
* Options for a single section, such as how many changed files are listed.
