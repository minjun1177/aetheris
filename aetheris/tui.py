import contextlib
import contextvars
import math
import os
import re
import sys
import subprocess
import textwrap
import threading
from aetheris import config
from aetheris.config import S, tw, th, _hr
from aetheris.session import load_memory
from aetheris.context import (_estimate_tokens, _get_ctx_budget, _get_conv_pairs,
                                    token_turns)
from aetheris.skills import list_skills, skill_dirs
from aetheris import mcp_client
from aetheris import providers
from aetheris import toolspec
from aetheris import transcript


def _get_git_info() -> str:
    from aetheris import git_ops
    try:
        argv, env = git_ops.command("branch", "--show-current")
        if argv is None:
            return "none"
        branch = subprocess.check_output(argv, env=env, stderr=subprocess.DEVNULL, text=True, encoding="utf-8", errors="replace", shell=False, timeout=5).strip()
        if not branch: return "none"
        argv, env = git_ops.command("status", "--porcelain")
        status = subprocess.check_output(argv, env=env, stderr=subprocess.DEVNULL, text=True, encoding="utf-8", errors="replace", shell=False, timeout=5)
        return f"{branch} ({_describe_status(status)})"
    except Exception:
        return "none"


def _describe_status(porcelain: str) -> str:
    """`clean`, or what `git status --porcelain` lists, counted by kind.

    `??` is a file git has never seen. Counting it as "modified" told someone
    with one new file and no edits that they had changed something."""
    lines = [line for line in porcelain.splitlines() if line.strip()]
    untracked = sum(1 for line in lines if line.startswith("??"))
    modified = len(lines) - untracked
    parts = []
    if modified:
        parts.append(f"{modified} modified")
    if untracked:
        parts.append(f"{untracked} untracked")
    return ", ".join(parts) or "clean"

def _get_rules_info() -> str:
    for filename in ["CONVENTIONS.md", ".clauderc"]:
        if os.path.exists(filename):
            return f"{filename} (active)"
    return "none"

def _loaded_info() -> str:
    """What this session has to work with, counted, on one row."""
    from aetheris import plugins
    # Counted from the tool table, which is the only tool list (5.1). Scraping
    # the system prompt for it used to report "0 tools" on any model that
    # supports native tool calling, because the schemas travel with the request
    # there and never reach the prompt at all.
    parts = [f"{len(toolspec.TOOLS) + mcp_client.tool_count()} tools"]
    skills = len(list_skills())
    if skills:
        parts.append(f"{skills} skill{'s' if skills != 1 else ''}")
    servers = [s for s in mcp_client.all_servers() if s.state != "disabled"] if config.MCP_ENABLED else []
    if servers:
        connected = sum(s.state == "connected" for s in servers)
        parts.append(f"{len(servers)} mcp connecting" if mcp_client.startup_running()
                     else f"{connected}/{len(servers)} mcp")
    states = [plugins.state(p) for p in plugins.discover()]
    if "on" in states:
        parts.append(f"{states.count('on')} plugin{'s' if states.count('on') != 1 else ''}")
    # Off is a choice; these two are waiting for one.
    parts += [f"{states.count(s)} plugin {s}" for s in ("untrusted", "problem") if s in states]
    return " · ".join(parts)

# "AETHERIS" fits on one line in this face, at 64 columns. On a terminal too
# narrow even for that, a two-row face carries the same name in the same solid
# blocks rather than wrapping into nonsense.
_LOGO_WIDE = """\
     █████╗ ███████╗████████╗██╗  ██╗███████╗██████╗ ██╗███████╗
    ██╔══██╗██╔════╝╚══██╔══╝██║  ██║██╔════╝██╔══██╗██║██╔════╝
    ███████║█████╗     ██║   ███████║█████╗  ██████╔╝██║███████╗
    ██╔══██║██╔══╝     ██║   ██╔══██║██╔══╝  ██╔══██╗██║╚════██║
    ██║  ██║███████╗   ██║   ██║  ██║███████╗██║  ██║██║███████║
    ╚═╝  ╚═╝╚══════╝   ╚═╝   ╚═╝  ╚═╝╚══════╝╚═╝  ╚═╝╚═╝╚══════╝"""

_LOGO_NARROW = """\
    ▄▀█ █▀▀ ▀█▀ █ █ █▀▀ █▀█ █ █▀
    █▀█ ██▄  █  █▀█ ██▄ █▀▄ █ ▄█"""

# Derived rather than written down. It was a literal 66 until the rename
# narrowed the face to 64, and a threshold that outlives the art it measures
# shows the narrow face on a terminal with room to spare for the wide one.
_LOGO_WIDTH = max(len(row) for row in _LOGO_WIDE.splitlines())

# What the welcome and the prompt under it take besides the logo and the facts:
# the hint, one blank line, and the prompt - its line, a rule on either side of
# it, and the mode.
_WELCOME_CHROME = 6


def _facts() -> list:
    """The welcome's rows, as (label, value) - one for each row on screen, for
    `_logo` counts them. `rules` and `memory` only for someone who has any."""
    rules, memories = _get_rules_info(), len(load_memory())
    room = max(1, config.tw() - len("  workspace  "))
    # Whole, over as many rows as it takes: it says what is wrong with the model.
    model = config.wrap_cells(providers.status_line(), room, by_word=True)
    facts = [("model", model[0]), *(("", row) for row in model[1:]),
             ("workspace", config.clip_cells(f"{os.getcwd()} · {_get_git_info()}", room)),
             ("loaded", config.clip_cells(_loaded_info(), room))]
    if rules != "none":
        facts.append(("rules", rules))
    if memories:
        facts.append(("memory", f"{memories} item{'s' if memories != 1 else ''}"))
    return facts


def _tip_rows() -> int:
    """The prompt_toolkit tip: one more row, when there is one to print."""
    return 0 if config.PROMPT_TOOLKIT_AVAILABLE else 1

def _logo(facts: int) -> str:
    """The face, sized to the terminal it is about to be printed into, over
    `facts` rows of them.

    Both directions matter and only one of them used to. The wide face is
    six rows and the rest of the welcome comes under it; on a terminal
    shorter than both the whole banner scrolled off before the person could
    read it - the art went first, being at the top, so the one thing they
    were meant to see was the one thing they never did.
    """
    rows = len(_LOGO_WIDE.splitlines()) + 2        # a blank line above and below
    fits = (config.tw() >= _LOGO_WIDTH + 2
            and th() >= rows + facts + _WELCOME_CHROME + _tip_rows())
    return f"{S.ACCENT}{S.BOLD}\n{_LOGO_WIDE if fits else _LOGO_NARROW}\n{S.R}"


def file_problems() -> list:
    """What is wrong with the person's own files, to be said at start-up."""
    from aetheris import hooks, permissions
    permissions.load_rules()
    hooks.load()
    providers.load_state()
    return [*config.SETTINGS_PROBLEMS, *(problem for problem in (
        permissions.file_problem, hooks.file_problem, providers.file_problem) if problem)]


def _welcome():
    facts = _facts()
    print(_logo(len(facts)))
    for label, value in facts:
        print(f"  {S.GRAY}{label:<11}{S.R}{S.WHITE}{value}{S.R}")
    print(f"  {S.ACCENT}/help{S.GRAY} for commands · {S.ACCENT}/exit{S.GRAY} to quit{S.R}")
    narrow = len(_LOGO_NARROW.splitlines()) + 2
    if _tip_rows() and th() >= narrow + len(facts) + _WELCOME_CHROME + _tip_rows():
        # Only where it fits: on a terminal with no row to spare, the tip
        # pushed the logo off the top - the one thing meant to be seen.
        print(f"  {S.WARN}⚠ Tip: pip install prompt_toolkit for history & autocompletion.{S.R}")
    for problem in file_problems():
        # Always shown, room or not: a setting silently at its default - the
        # sandbox off, say - is worth a row of the banner.
        print(f"  {S.WARN}⚠ {problem}{S.R}")
    # Exactly one blank line, and no rule: the prompt brings its own, and every
    # row spent here is a row of the banner that scrolls off the top before it
    # is read.
    print()


_COLOUR = re.compile(r"\033\[[0-9;]*m")


def _hook_rows(text: str, colours: bool = False) -> list:
    """What a hook said, as rows to draw in a gutter, no wider than the
    terminal: nothing in it moves the cursor, and `colours` keeps its own."""
    # U+2600-26FF (a cloud, a warning sign) are drawn two cells wide by some
    # terminals and counted as one: a second space keeps the next letter clear.
    text = re.sub(r"([\u2600-\u26ff]\ufe0f?) (?! )", r"\1  ", text)
    text = config._TERMINAL_CODES.sub(
        lambda code: code[0] if colours and _COLOUR.fullmatch(code[0]) else "", text)
    rows, lit = [], ""
    for line in text.splitlines():
        line = "".join(part if _COLOUR.fullmatch(part) else config._CONTROL.sub(" ", part)
                       for part in config._ESCAPE.split(line.expandtabs(4)))
        for row in config.wrap_cells(line.rstrip(), max(20, config.tw() - 6), by_word=True):
            rows.append(lit + row if row else "")
            # Every row is closed where it ends, so what is still lit there is
            # lit again on the next.
            for code in _COLOUR.findall(row):
                if re.match(r"\033\[0*[;m]", code):       # a reset, with or without a new colour
                    lit = ""
                lit += "" if re.fullmatch(r"\033\[[0;]*m", code) else code
    return rows


def show_hook_failure(message: str) -> None:
    for index, row in enumerate(_hook_rows(message)):
        print(f"  {S.WARN}{'   ' if index else '⚠  '}{row}{S.R}" if row else "")


def show_hook_note(who: str, text: str, full: bool = False) -> None:
    """A hook's `systemMessage`: one row, and Ctrl+O has the rest of it."""
    from aetheris import screen
    who = config.clip_cells(who, min(40, max(8, config.tw() // 3)))
    if full:
        print(f"  {S.GRAY}◆ {who}{S.R}")
        for row in _hook_rows(text, colours=True):
            print(f"    {row}{S.R}" if row else "")
        return
    rows = _hook_rows(text)
    lines = [line for line in config._TERMINAL_CODES.sub("", text).splitlines() if line.strip()]
    room = max(1, config.tw() - len("  ◆   ") - sum(map(config.cell_width, who)) - 1)
    first = rows[0] if rows else ""
    if len(rows) == 1 and sum(map(config.cell_width, first)) <= room:
        print(f"  {S.GRAY}◆ {who}  {first}{S.R}")
        return
    more = f"… +{len(lines) - 1} line{'s' if len(lines) != 2 else ''} (Ctrl+O)" if len(lines) > 1 else "… (Ctrl+O)"
    first = config.clip_cells(first, max(1, room - len(more) - 1)).rstrip("…").rstrip()
    mark = screen.written()
    print(f"  {S.GRAY}◆ {who}  {first} {S.MUTED}{more}{S.R}")
    screen.tag(mark, ("note", (who, text)))


# Every slash command, written down once.
#
# `_show_help` renders this and `app.py` builds its completion menu from
# `command_names()`, so a command cannot be added to one and forgotten by the
# other - which is exactly how `/mcp on`, `/tdd off` and `/set <NAME>` ended up
# working but undocumented. The same reasoning as `toolspec.TOOLS`: one table,
# rendered rather than transcribed (invariant 5.1).
#
# `[on/off]` rather than `<on/off>` throughout, and one row per switch rather
# than two, because every switch here behaves the same way - typed alone it
# says what it does and where it stands, and `on` or `off` changes it. That was
# true of three of them and an error message on the other six.
COMMANDS = (
    # -- getting around ----------------------------------------------------
    ("/help [all]", "The commands most sessions need. /help all lists every one, "
                    "and the keys"),
    ("/clear", "Forget the conversation and start a fresh one"),
    ("/usage", "What this conversation has cost: one bar per turn, the "
               "cumulative total, and what every request pays before the "
               "conversation is even counted"),
    ("/exit", "Leave the chat. /quit does the same"),
    ("/restart", "Start Aetheris again in this conversation - after /update, or an edit to "
                 "sidebar.json"),
    ("/update", "Whether a newer Aetheris is out, and install it if you say so"),
    ("/changelog", "What is new in this version, and in the ones after it"),
    ("/doctor", "Check the install, the provider, the config files and the tools "
                "this needs, and say how to fix what is wrong"),

    # -- which model answers -----------------------------------------------
    ("/connect", "Pick a provider and one of its models, step by step"),
    ("/connect <provider> [model]", "Connect straight to one, e.g. /connect anthropic"),
    ("/connect status", "Every provider, whether it can be used, and where its key comes from"),
    ("/connect forget <provider>", "Delete the API key saved for a provider"),
    ("/model", "Show the connected provider and pick another of its models"),
    ("/models", "List the models the connected provider offers"),
    ("/context [tokens]", "How much of the conversation this model is sent, and "
                          "where the number comes from. With a number, set it for "
                          "this model only - e.g. /context 200k; default takes it back"),
    ("/effort [level]", "How hard this model reasons - low, medium, high and the "
                        "rest in its provider's own words. Alone it offers them; "
                        "default leaves it to the model"),

    # -- conversations -----------------------------------------------------
    ("/sessions [words]", "Saved conversations, newest first - by title or by what was said"),
    ("/sessions delete [title]", "Pick a saved conversation and delete its file, after a yes"),
    ("/sessions rename [title]", "Pick a saved conversation and give it a new title"),
    ("/load <id|title>", "Open a saved conversation directly, by id or by title"),
    ("/title [name]", "Show this session's title, or set it"),
    ("/fork [title]", "Carry on in a copy of this conversation; the original stays "
                      "saved as it is, for /load"),
    ("/export [filename]", "Write the conversation out as markdown"),
    ("/backup [file]", "Choose parts of ~/.aetheris - settings, models, keys, MCP, "
                       "permissions, skills, sessions - and write them to one zip, "
                       "to /restore on another machine"),
    ("/restore <file>", "Bring in the parts of a /backup you choose; asks before "
                        "replacing what is already here"),
    ("/rewind [n]", "Take back the last prompt and everything after it - or the last n - "
                    "and put it back in the box to edit. Files stay; /undo is for those"),
    ("/compact [focus]", "Summarise the conversation now, keeping the last exchange - "
                         "with a focus, what the summary must keep in full"),
    ("/btw <question>", "Ask on the side: answered from this conversation and no tool "
                        "is run. Esc dismisses it unkept; f keeps it in the conversation"),
    ("/copy [n] [file]", "Copy the latest answer - or the nth latest, or one of its code "
                         "blocks - without its frame; with a file name, write it there"),

    # -- work that runs later, or on its own --------------------------------
    ("/loop <interval> <prompt>", "Send a prompt again and again - /loop 5m check the CI "
                                  "and fix what fails. A slash command works too"),
    ("/schedule <when> <prompt>", "Send a prompt once, later - /schedule in 20m ..., "
                                  "/schedule at 14:30 ..."),
    ("/tasks", "The loops, the scheduled prompts and the background commands of this session"),
    ("/tasks stop <id|all>", "Stop a loop, a scheduled prompt or a background command"),

    # -- the project -------------------------------------------------------
    ("/init [focus]", "Have the model study this project and write its AGENTS.md - "
                      "or improve the instructions file it already has"),
    ("/add-dir [path]", "Make another directory part of the project for this session: "
                        "reads there are not asked about. Alone, list them"),

    # -- what the model is allowed to do -----------------------------------
    ("/mode [name]", "How much runs without asking: manual, plan, accept-edits, "
                     "deepthink or auto. Shift+Tab at the prompt moves through them"),
    ("/perms", "The rules that decide what runs without asking"),
    ("/perms reload", "Re-read the permission rule files"),
    ("/perms allow|deny <rule>", "Add a rule, e.g. /perms allow run_cmd(git *)"),
    ("/secrets", "The .env and credential files hidden from the model, SECRET_USE, and "
                 "the commands not run because they use a secret"),
    ("/secrets run <n>", "Run one of those now, with the secret filled in; the model is told how it went"),
    ("/secrets forget [n]", "Drop one of them, or all"),
    ("/secrets rules", "Where each .env value may be sent without asking, and SECRET_RULES"),
    ("/secrets allow <NAME> <host>", "Let a .env value go to a host (*.example.com works), "
                                     "kept in .permissions.json"),
    ("/secrets remove <NAME> [host]", "Take that back, for one host or all"),
    ("/hooks", "Your own commands run before a tool, after one, and when a turn ends"),
    ("/hooks reload", "Re-read hooks.json and the project's .hooks.json"),
    ("/plugin", "Plugins in use: installed here, Claude Code's, and your own folders"),
    ("/plugin search <text>", "Find plugins in your marketplaces and Claude's plugin directory"),
    ("/plugin install <name>[@market]", "Install a plugin (asks before anything of it runs)"),
    ("/plugin update [name]", "Install newer versions of plugins installed here"),
    ("/plugin uninstall <name>", "Remove a plugin installed here"),
    ("/plugin marketplace", "Marketplaces: list, add <owner/repo|URL|dir>, update, remove"),
    ("/plugin directory [on|off]", "Use Claude's plugin directory (an unofficial API)"),
    ("/plugin add <dir>", "Use a plugin folder (asks once before anything of it runs)"),
    ("/plugin remove <name>", "Stop using a plugin folder you added, or one installed here"),
    ("/plugin enable <name>", "Turn a plugin on"),
    ("/plugin disable <name>", "Turn a plugin off"),
    ("/artifacts [open] [n]", "What an Attacca agent made in this session - shown "
                              "here, or opened in the browser"),
    ("/tdd [request]", "Run one request with this project's test files locked, so "
                       "\"make the test pass\" cannot be answered by editing the test"),
    ("/tdd off", "Lift that lock again"),

    # -- taking it back ----------------------------------------------------
    ("/undo", "Take back the last file change the AI made"),
    ("/diff [n|all]", "What the AI committed this session, file by file - one "
                      "commit's patch, or the net change to every file it touched"),

    # -- how it answers ----------------------------------------------------
    ("/system <prompt>", "Put a persona in front of the system prompt"),
    ("/system reset", "Take that persona back out"),
    ("/set", "Every setting, with the ones you have changed marked"),
    ("/set <NAME>", "Show one of them on its own"),
    ("/set <NAME> <value>", "Change a setting, now and for the next session. The switches "
                            "are settings too: /set DEEPTHINK on, /set AUTO_ALLOW off, "
                            "/set PLANMODE on, /set AUTO_VERIFY on ..."),
    ("/set <NAME> default", "Put it back to what config.py says"),

    # -- skills and MCP servers --------------------------------------------
    ("/skills", "The skills on disk, and which are loaded"),
    ("/skills reload", "Rescan the skill directories"),
    ("/skills enable|disable <name>", "Use, or stop using, one of Claude Code's skills"),
    ("/skill <name>", "Load one into this conversation yourself"),
    ("/commands", "Your own slash commands - a prompt in ~/.aetheris/commands/<name>.md "
                  "or .aetheris/commands/<name>.md is /<name>"),
    ("/mcp", "The attached MCP servers, and what each one exposes"),
    ("/mcp <name>", "One server in full: why it failed, what it exposes"),
    ("/mcp tools|prompts|all [name]", "List what a server exposes, in full"),
    ("/mcp resources [name]", "List the resources the servers expose"),
    ("/mcp prompt <server> <name>", "Fetch a server's prompt into the conversation"),
    ("/mcp reload", "Re-read .mcp.json and reconnect every server"),
    ("/mcp connect <name>", "Reconnect a single server"),
    ("/mcp disable|enable <name>", "Keep a server off across sessions, or turn it back on"),
    ("/mcp login <name>", "Log in to a server: type its API key(s), or OAuth in the browser"),
    ("/mcp logout <name>", "Forget the stored keys or OAuth login for a server"),
    ("/mcp [on/off]", "Whether MCP servers are used at all"),

    # -- the other agents, and the scratch VM ------------------------------
    ("/agents", "The other AI agents working in this project, and what each holds"),
    ("/agents defined", "The sub-agents defined by .md files, and what each may use"),
    ("/agents say <text>", "Say something to all of them yourself"),
    ("/agents release <path>", "Take a file back from the agent holding it"),
    ("/agents clear [dm|everyone]", "Wipe messages off the board - it is shared, so for everyone"),
    ("/agents plan [text]", "The one plan every agent here shares; with text, set it"),
    ("/agents [on/off]", "Whether this session appears on the agent board"),
    ("/remote [on/off]", "Whether this session can be driven from a browser - the "
                         "transcript, the prompt and the approvals, on your phone. "
                         "/remote on lan opens it to this machine's network rather "
                         "than to this machine only"),
    ("/remote qr", "The link as a QR code, for pointing a phone at"),
    ("/remote forget", "Drop every browser that has paired; the link still works"),
    ("/vm", "The Python scratch process run_python uses, and where it runs"),
    ("/vm reset", "Throw away every variable the model left in it"),
    ("/vm stop", "End the process; the next run_python starts a new one"),
)

# Not slash commands: these two act on the line being typed, so they are listed
# apart from the table rather than pretending to belong to it.
PREFIXES = (
    ("@<path>", "Attach a file or directory to the message. Typing @ opens a "
                "list of what is here - arrows to move, Tab to insert"),
    ("!<command>", "Run a shell command yourself. Its output joins the "
                   "conversation, so the next question can be about it"),
)

# Keys rather than text. Apart from `PREFIXES` because that table is also what
# the remote offers a phone, and a phone has no Ctrl key to press.
KEYS = (
    ("Ctrl+C", "Stop what is running - a reply, a command, a tool. Pressed "
               "again within a second, leave"),
    ("Esc", "Stop the turn - a reply or a tool - to say what to do instead. "
            "Never leaves"),
    ("Ctrl+D", "Leave at once"),
    ("Shift+Tab", "Next mode: manual, plan, accept edits, deepthink, auto - "
                  "shown under the prompt. In the completion menu, the item before"),
    ("Ctrl+O", "Expand the whole conversation - every thought, every call's "
               "arguments and result in full - and press again to collapse it"),
    ("Mouse drag", "Select and copy what is above the prompt - a thought without "
                   "its gutter, an answer without what is under it. Shift+drag is "
                   "the terminal's own selection; /set MOUSE_SELECT off leaves the "
                   "mouse to the terminal"),
    ("Mouse wheel", "Scroll back. The first notch hands the mouse to the terminal; "
                    "any key takes it back"),
    ("Right click", "Paste"),
)


def command_names() -> list:
    """The bare commands, for the completion menu - `/mcp` once, not six times."""
    names = []
    for entry, _ in COMMANDS:
        name = entry.split()[0]
        if name not in names:
            names.append(name)
    return names


# Spellings that are not rows of their own. `/quit` is `/exit`, described once
# and offered twice.
ALIASES = {"/quit": "/exit", "/plugins": "/plugin"}

# Nine on/off commands that were each a setting under another name - nine
# more rows in /help, and nine more things to learn, for what `/set` already
# does. `/set NAME on|off` is now the one way /help shows. The old names still
# work exactly as they did - for this session only, which is what they always
# meant - and say once that `/set` is the way that lasts. They are kept out of
# the menu and /help; `app.py` answers them through `_switch`, which reads this.
SWITCHES = {
    "/autotitle": "AUTO_TITLE",
    "/record": "SAVE_CHAT_HISTORY",
    "/automode": "AUTO_ALLOW",
    "/planmode": "PLANMODE",
    "/autocommit": "GIT_AUTO_COMMIT",
    "/autoverify": "AUTO_VERIFY",
    "/deepthink": "DEEPTHINK",
    "/think": "SHOW_THINKING",
    "/fullcontent": "RETURN_ALL_FILE_CONTENT",
}

# A bracketed word is a placeholder for something only the person knows - a
# path, a rule, a request. `[on/off]` is the exception: both of its values are
# literally what you type, so they are worth offering.
_CHOICES = {"[on/off]": ("on", "off"), "[all]": ("all",)}

# What a bare /help shows: the six a first session needs - which model, which
# conversation, how to change a setting, how to take an edit back, and how to
# start again or leave. Forty rows at once was the list nobody read to the
# end, and the useful six were somewhere in it. Picked out of `COMMANDS` by
# their row, so the words are the table's and cannot drift from it.
COMMON = ("/connect", "/sessions [words]", "/set <NAME> <value>", "/undo", "/clear",
          "/exit")


def _describe(command: str) -> str:
    """What a command does, from the first row that names it."""
    for entry, description in COMMANDS:
        if entry.split()[0] == command:
            return description
    return ""


def _variants(entry: str) -> list:
    """The concrete lines one table row can be typed as, and how each reads.

    A row is written to be read - `/mcp tools|prompts|all [name]`,
    `/perms allow|deny <rule>` - so the alternatives are expanded and the
    placeholders dropped at the first one. Each variant carries its *own*
    spelling rather than the row it came from: three suggestions all displayed
    as `tools|prompts|all` say nothing about which is which.

    Returns (what to insert, what to show) pairs.
    """
    tokens = entry.split()
    lines = [[tokens[0]]]
    tail = []
    for index, token in enumerate(tokens[1:], 1):
        options = _CHOICES.get(token)
        if options is None:
            if token.startswith(("<", "[")):
                tail = tokens[index:]       # free text: shown, never completed
                break
            options = token.split("|")
        lines = [line + [option] for line in lines for option in options]
    if len(lines[0]) == 1:
        return []                   # the bare command, offered on its own below
    suffix = (" " + " ".join(tail)) if tail else ""
    return [(" ".join(line), " ".join(line) + suffix) for line in lines]


def _dynamic(command: str, typed: str) -> list:
    """Names only this machine knows: the settings, the skills, the providers.

    These are the completions worth having most, because they are the ones
    nobody remembers - `/set` has sixty names and `/skill` has whatever is on
    disk. Each is cheap to ask and wrapped, so a menu can never be what breaks.
    """
    rows = []
    try:
        if command == "/set" and typed.count(" ") == 1:
            for name, value in sorted(config.settable().items()):
                rows.append((f"/set {name}", f"/set {name}",
                             f"now {_fmt_setting(value)}"))
        elif command == "/set" and typed.count(" ") == 2:
            # A switch offers its two values, as the commands it replaced did.
            name = typed.split(" ")[1].upper()
            value = config.settable().get(name)
            if isinstance(value, bool):
                for word in ("on", "off"):
                    rows.append((f"/set {typed.split(' ')[1]} {word}",
                                 f"/set {name} {word}", f"now {_fmt_setting(value)}"))
        elif command == "/skill" and typed.count(" ") == 1:
            for skill in list_skills():
                rows.append((f"/skill {skill['name']}", f"/skill {skill['name']}",
                             skill["description"][:80]))
        elif command == "/connect" and typed.count(" ") == 1:
            for name in providers.PROVIDERS:
                provider = providers.build(name)
                rows.append((f"/connect {name}", f"/connect {name}",
                             provider.ready(ask=False) or f"ready · {provider.model}"))
        elif command == "/mcp" and typed.split(" ")[1:2] in (["connect"], ["enable"], ["disable"]) \
                and typed.count(" ") >= 2:
            sub = typed.split(" ")[1]
            for server in mcp_client.all_servers():
                # Only the servers the command would change.
                if (sub == "enable") != (server.state == "disabled"):
                    continue
                rows.append((f"/mcp {sub} {server.name}", f"/mcp {sub} {server.name}",
                             server.state))
        elif command == "/mcp" and typed.count(" ") == 1:
            for server in mcp_client.all_servers():
                rows.append((f"/mcp {server.name}", f"/mcp {server.name}", server.state))
    except Exception:
        return []
    return rows


def reserved_names() -> set:
    """Every built-in command, without its slash - what a command file may not be named."""
    names = set(command_names()) | set(ALIASES) | set(SWITCHES) | {"/exit", "/quit"}
    return {name.lstrip("/") for name in names}


def _custom_commands() -> list:
    """(insert, show, describe) for the person's own commands. Never raises."""
    try:
        from aetheris import commands
        found, _ = commands.discover(reserved_names())
    except Exception:
        return []
    return [(f"/{name}", f"/{name}", entry["description"] or entry["path"])
            for name, entry in sorted(found.items())]


def complete_command(text: str) -> list:
    """What could follow `text`, as (insert, show, describe) rows.

    Two questions, and the space between them decides which is being asked.
    Before it, the command itself - every name that starts the way this one
    does, each with what it is for. After it, what may come next: the
    sub-commands the table lists, and the names this machine can supply.
    """
    text = text.lstrip()
    if not text.startswith("/"):
        return []

    if " " not in text:
        rows = []
        for name in command_names():
            if name.startswith(text):
                rows.append((name, name, _describe(name)))
        for alias, target in ALIASES.items():
            if alias.startswith(text):
                rows.append((alias, alias, _describe(target)))
        for insert, shown, meta in _custom_commands():
            if insert.startswith(text):
                rows.append((insert, shown, meta))
        return rows

    command = text.split()[0]
    rows, seen = [], set()
    for entry, description in COMMANDS:
        if entry.split()[0] != command:
            continue
        for line, shown in _variants(entry):
            if line.startswith(text) and line not in seen:
                seen.add(line)
                rows.append((line, shown, description))
    for insert, shown, meta in _dynamic(command, text):
        if insert.startswith(text) and insert not in seen:
            seen.add(insert)
            rows.append((insert, shown, meta))
    return rows


def _show_rows(rows) -> None:
    """One aligned, wrapped column of names against another of descriptions.

    Wrapped rather than left to run off the edge: the table used to print each
    description on one line however long it was, so on any ordinary terminal
    the end of the longest - which is where the useful half of a sentence sits -
    was simply not on screen.
    """
    width = max(len(name) for name, _ in rows)
    room = max(24, tw() - width - 6)
    for name, description in rows:
        lines = textwrap.wrap(description, room) or [""]
        print(f"  {S.ACCENT}{name:<{width}}{S.R}  {S.GRAY}{lines[0]}{S.R}")
        for line in lines[1:]:
            print(f"  {' ' * width}  {S.GRAY}{line}{S.R}")


def _show_help(everything: bool = False):
    """`/help`: the common few. `/help all`: every command, and the keys."""
    rows = COMMANDS if everything else [row for name in COMMON
                                        for row in COMMANDS if row[0] == name]
    print()
    print(f"  {S.BOLD}{S.ACCENT}Commands{S.R}")
    print(f"  {_hr(width=44)}")
    _show_rows(rows)
    print()
    print(f"  {S.BOLD}{S.ACCENT}In a message{S.R}")
    print(f"  {_hr(width=44)}")
    _show_rows(PREFIXES)
    print()
    if not everything:
        print(f"  {S.GRAY}{S.ACCENT}/help all{S.GRAY} lists all {len(command_names())} "
              f"commands and the keys. Typing {S.ACCENT}/{S.GRAY} opens the same list "
              f"as a menu.{S.R}")
        print()
        return
    print(f"  {S.BOLD}{S.ACCENT}Keys{S.R}")
    print(f"  {_hr(width=44)}")
    _show_rows(KEYS)
    print()


def _declined_claude_skills() -> None:
    from aetheris import claudesetup
    off = [item.name for item in claudesetup.items("skill") if claudesetup.decision(item) is False]
    if off:
        print(f"\n  {S.GRAY}Claude Code skills you said no to: {', '.join(off)} - "
              f"/skills enable <name> turns one on.{S.R}")


def _print_skill(skill: dict) -> None:
    """One skill's block in `/skills`: name, description, tools, file."""
    wrap_width = max(30, tw() - 12)
    marker = f"  {S.OK}◀ loaded{S.R}" if skill["name"] in config.LOADED_SKILLS else ""
    print(f"  {S.ACCENT}{skill['name']}{S.R} {S.MUTED}[{skill['source']}]{S.R}{marker}")
    for line in textwrap.wrap(skill["description"], width=wrap_width) or [""]:
        print(f"  {S.MUTED}│{S.R}  {S.GRAY}{line}{S.R}")
    if skill["allowed_tools"]:
        print(f"  {S.MUTED}│{S.R}  {S.MUTED}tools: {', '.join(skill['allowed_tools'])}{S.R}")
    print(f"  {S.MUTED}╰─ {skill['path']}{S.R}")


def _show_skills():
    items = list_skills()
    print()
    print(f"  {S.BOLD}{S.ACCENT}Skills{S.R}")
    print(f"  {_hr(width=60)}")

    if not items:
        print(f"  {S.GRAY}No skills found. Create one at:{S.R}")
        for source, directory in skill_dirs():
            print(f"  {S.GRAY}•{S.R} {os.path.join(directory, '<skill-name>', 'SKILL.md')} {S.MUTED}({source}){S.R}")
        _declined_claude_skills()
        print()
        return

    for skill in items:
        _print_skill(skill)
    _declined_claude_skills()
    print(f"\n  {S.GRAY}Load one with {S.ACCENT}/skill <name>{S.GRAY}, or let the model call {S.ACCENT}use_skill{S.GRAY} on its own.{S.R}\n")


def _show_secret_grants() -> None:
    """Where each `.env` value may be sent without asking (`/secrets rules`)."""
    from aetheris import permissions
    grants = permissions.secret_grants()
    if not grants:
        return
    print(f"\n  {S.INFO}secrets{S.R} {S.GRAY}(where a .env value may be sent - /secrets rules){S.R}")
    for name, host, where in grants:
        print(f"  {S.MUTED}│{S.R}  {S.WHITE}{name}{S.R} → {host} "
              f"{S.MUTED}{'(this session)' if where == 'this session' else ''}{S.R}")


def _show_perms():
    """`/perms` - the rules that decide what runs without asking."""
    from aetheris import permissions

    permissions.load_rules()
    print()
    print(f"  {S.BOLD}{S.ACCENT}Tool Permissions{S.R}")
    print(f"  {_hr(width=60)}")

    if not config.PERMISSIONS_ENABLED:
        print(f"  {S.WARN}Permission rules are off (config.PERMISSIONS_ENABLED = False).{S.R}")
        _show_secret_grants()        # these hold either way: SECRET_USE is not a rule
        print()
        return

    for problem in permissions.errors:
        print(f"  {S.ERR}✗ {problem}{S.R}")
    for path in permissions.untrusted:
        print(f"  {S.WARN}⚠ {path} is not trusted - only its deny rules apply. "
              f"/perms reload asks again.{S.R}")

    denied = permissions.rules_for("deny")
    allowed = permissions.rules_for("allow")

    def row(rule):
        # A rule written by hand is checked here too, not only one added with
        # /perms: a misspelt deny is a deny the person trusts and that never fires.
        dead = permissions.names_no_tool(rule)
        mark = f"  {S.WARN}⚠ no tool is called {dead} - never matches{S.R}" if dead else ""
        print(f"  {S.MUTED}│{S.R}  {S.WHITE}{config.visible(rule)}{S.R}{mark}")

    if denied:
        print(f"  {S.ERR}deny{S.R} {S.MUTED}(never runs, never asks){S.R}")
        for rule, source in denied:
            row(rule)
    if allowed:
        if denied:
            print(f"  {S.MUTED}│{S.R}")
        print(f"  {S.OK}allow{S.R} {S.MUTED}(runs without asking){S.R}")
        for rule, source in allowed:
            row(rule)

    if not denied and not allowed:
        print(f"  {S.GRAY}No rules. Every guarded tool asks for approval.{S.R}")
        print(f"  {S.GRAY}Answer {S.ACCENT}a{S.GRAY} at an approval prompt to add one, or write:{S.R}")
        for source, path in permissions.config_paths()[::2]:
            print(f"  {S.GRAY}•{S.R} {path} {S.MUTED}({source}){S.R}")
    else:
        print(f"  {S.MUTED}╰─{S.R}")
        for path in permissions.rule_sources():
            print(f"  {S.MUTED}   {path}{S.R}")

    _show_secret_grants()

    state = "OFF" if config.AUTO_ALLOW else "ON"
    print(f"\n  {S.GRAY}Approval prompts are {state}"
          f"{S.GRAY} (/automode toggles them for everything at once){S.R}\n")


def _plural(n: int, noun: str) -> str:
    return f"{n} {noun}{'s' if n != 1 else ''}"


def _show_mcp(detail: str = "", only: str = ""):
    """`/mcp` - the state of every configured server, and what it exposes."""
    servers = mcp_client.all_servers()
    if only:
        wanted = mcp_client.get_server(only)
        if wanted is None:
            print(f"\n  {S.ERR}✗ No MCP server named '{only}'.{S.R}\n")
            return
        servers = [wanted]
    print()
    print(f"  {S.BOLD}{S.ACCENT}MCP Servers{S.R}")
    print(f"  {_hr(width=60)}")

    if not config.MCP_ENABLED:
        print(f"  {S.WARN}MCP is off.{S.R} {S.GRAY}/mcp on attaches the servers; "
              f"/set MCP_ENABLED on keeps it on.{S.R}\n")
        return

    for problem in getattr(mcp_client.load_servers, "errors", []):
        print(f"  {S.ERR}✗ {problem}{S.R}")
    for path in mcp_client.untrusted:
        print(f"  {S.WARN}⚠ {path} is not trusted - none of its servers are started. "
              f"/mcp reload asks again.{S.R}")

    if not servers:
        print(f"  {S.GRAY}No servers configured. Declare one in:{S.R}")
        for source, path in mcp_client.config_paths():
            print(f"  {S.GRAY}•{S.R} {path} {S.MUTED}({source}){S.R}")
        print(f"\n  {S.GRAY}Example:{S.R}")
        print(f'  {S.MUTED}{{"mcpServers": {{"files": {{"command": "npx", "args": ["-y", "@modelcontextprotocol/server-filesystem", "."]}}}}}}{S.R}')
        print()
        return

    state_style = {
        "connected": (S.OK, "●"),
        "failed":    (S.ERR, "✗"),
        "disabled":  (S.MUTED, "○"),
        "idle":      (S.GRAY, "○"),
    }
    wrap_width = max(30, tw() - 12)

    for server in servers:
        colour, glyph = state_style.get(server.state, (S.GRAY, "○"))
        version = server.info.get("version", "")
        title = server.info.get("name", "") or server.name
        print(f"  {colour}{glyph}{S.R} {S.ACCENT}{server.name}{S.R} "
              f"{S.MUTED}[{server.source}]{S.R} {colour}{server.state}{S.R}"
              f"{f'  {S.MUTED}{title} {version}{S.R}' if server.state == 'connected' else ''}")
        transport = server.transport.kind if server.transport else (
            "stdio" if server.spec.get("command") else "http")
        print(f"  {S.MUTED}│{S.R}  {S.GRAY}{transport}:{S.R} {S.MUTED}{server.target[:wrap_width]}{S.R}")

        if server.state == "connected":
            counts = [_plural(len(server.tools), "tool")]
            if server.resources:
                counts.append(_plural(len(server.resources), "resource"))
            if server.prompts:
                counts.append(_plural(len(server.prompts), "prompt"))
            if mcp_client.is_lazy(server):
                counts.append(f"{S.WARN}announced only{S.R}{S.GRAY}"
                              f" - the model calls use_mcp_server for these")
            elif mcp_client.lazy_enabled() and server.name in config.LOADED_MCP_SERVERS:
                counts.append(f"{S.OK}loaded{S.R}{S.GRAY} this conversation")
            print(f"  {S.MUTED}│{S.R}  {S.GRAY}{' · '.join(counts)}{S.R}")
            if server.signed_out:
                print(f"  {S.MUTED}│{S.R}  {S.WARN}not signed in - its tools are listed, but "
                      f"calling them fails until /mcp login {server.name}{S.R}")
            if detail in ("tools", "all") and server.tools:
                for tool in server.tools:
                    description = " ".join(str(tool.get("description") or "").split())
                    print(f"  {S.MUTED}│{S.R}    {S.WHITE}{mcp_client.qualified_name(server, tool.get('name', ''))}{S.R}")
                    if description:
                        for line in textwrap.wrap(description, width=wrap_width - 6)[:2]:
                            print(f"  {S.MUTED}│{S.R}      {S.GRAY}{line}{S.R}")
            if detail in ("prompts", "all") and server.prompts:
                for prompt in server.prompts:
                    print(f"  {S.MUTED}│{S.R}    {S.PURPLE}prompt{S.R} {S.WHITE}{prompt.get('name', '')}{S.R}"
                          f"  {S.GRAY}{' '.join(str(prompt.get('description') or '').split())[:70]}{S.R}")
        elif server.state == "disabled":
            why = (server.error if server.error
                   else f"/mcp enable {server.name} turns it on"
                   if server.name in (config.MCP_DISABLED or [])
                   else f"switched off in {server.config_file}")
            print(f"  {S.MUTED}│  {why}{S.R}")
        elif server.state == "failed" and not only:
            # The overview stays one line a server; `/mcp <name>` has the rest.
            print(f"  {S.MUTED}│{S.R}  {S.ERR}{mcp_client.short_error(server.error)}{S.R}"
                  f"  {S.GRAY}/mcp {server.name} for details{S.R}")
        elif server.state == "failed":
            # Asked about by name: this is where somebody comes *because* it
            # failed, so the reason is all here - an HTML error page read as
            # text, and capped all the same.
            lines = [part for paragraph in mcp_client.readable_error(server.error).splitlines()
                     for part in textwrap.wrap(paragraph, width=wrap_width)]
            for line in lines[:40]:
                print(f"  {S.MUTED}│{S.R}  {S.ERR}{line}{S.R}")
            if len(lines) > 40:
                print(f"  {S.MUTED}│  … {len(lines) - 40} more line(s){S.R}")
        print(f"  {S.MUTED}╰─{S.R}")

    print(f"\n  {S.GRAY}Reload with {S.ACCENT}/mcp reload{S.GRAY} · see every tool with {S.ACCENT}/mcp tools{S.GRAY}.{S.R}\n")


# File tools whose change is drawn as a diff (`tools._show_diff`): their text
# arguments are only counted in the call above it, not printed twice.
_DIFFED = {"write_file", "edit_file", "multi_edit", "edit_notebook"}
_DIFFED_KEYS = {"content", "old_content", "new_content", "edits"}


# Set when a question got no answer because input is closed (`-p`, a pipe):
# the tool's "User denied" is then nobody's decision, and the model is told so.
# Per context, so a background sub-agent's refusal is not read as the main loop's.
UNANSWERED = contextvars.ContextVar("aetheris_unanswered", default=False)
# The tool call being run, (name, arguments), so an approval asked from inside
# a handler can tell a PermissionRequest hook what it is about; and that hook's
# reason, when it said no.
CALLING = contextvars.ContextVar("aetheris_calling", default=None)
HOOK_DENIAL = contextvars.ContextVar("aetheris_hook_denial", default="")

# One question on the screen at a time: sub-agents working side by side each
# ask from their own thread, and two `input()`s at once would split the answer.
_ASKING = threading.RLock()


class _GivenUp(Exception):
    """The sub-agent that is asking was stopped, so there is nothing to answer."""


def _given_up() -> bool:
    """Whether this is a sub-agent's question and the sub-agent has been stopped.

    Its thread goes on after Ctrl+C, and a question it had open went on reading
    the keyboard beside the prompt: a `y` typed there was taken for its yes.
    """
    from aetheris import subagent
    cancel = subagent.CANCEL.get()
    return cancel is not None and cancel.is_set()


def wait_for_question(seconds: float = 2.0) -> None:
    """Until a sub-agent just stopped has let go of the keyboard and put the
    terminal back: the prompt that comes next sets it for itself."""
    if _ASKING.acquire(timeout=seconds):
        _ASKING.release()


def _fmt_tool_call(name: str, arguments: dict, ref=None):
    """`ref` is the transcript entry this shows, when it was recorded earlier;
    the rows of a call cut to fit are marked with it, for Ctrl+O."""
    if config.SUBAGENT_QUIET:        # one of several at once: its calls are its own
        return
    ref = transcript.call(name, arguments) or ref
    with _tagged(ref, "call", name, arguments):
        _draw_tool_call(name, arguments)


@contextlib.contextmanager
def _tagged(ref, kind: str, name: str, body):
    """The rows printed inside, marked as showing entry `ref` - when what they
    show of it is cut, so that Ctrl+O has more of it to put in their place."""
    from aetheris import screen
    mark = screen.written()
    yield
    if ref and transcript.is_cut(kind, name, body):
        screen.tag(mark, ref)


def _draw_tool_call(name: str, arguments: dict):
    print()
    print(f"  {S.INFO}▸{S.R} {S.BOLD}{name}{S.R}")
    if arguments:
        items = list(arguments.items())
        cut = False
        for i, (k, v) in enumerate(items):
            is_last = (i == len(items) - 1)
            connector = "╰" if is_last else "├"
            val = str(v)
            if name in _DIFFED and k in _DIFFED_KEYS:
                # The diff under the call shows this, in context and in colour.
                count = val.count("\n") + (1 if val and not val.endswith("\n") else 0)
                val = f"{count} line{'s' if count != 1 else ''}"
            if len(val) > 120:
                val = val[:117] + "..."
                cut = True
            # One argument, one line - a newline inside it would start a row
            # outside the tree just as a wrapped one does.
            # And no escape acted on: a model's ESC[1A could otherwise draw over
            # the rows above, the command it is about to be asked about included.
            val = config.visible(" ".join(val.split()))
            lead = f"{config.visible(str(k))}: "
            room = tw() - 6 - sum(config.cell_width(c) for c in lead)
            rows = config.wrap_cells(val, room) if room >= 16 else [val]
            print(f"  {S.MUTED}{connector}─{S.R} {S.GRAY}{lead}{S.R}{rows[0]}")
            rail = " " if is_last else "│"
            for row in rows[1:]:
                print(f"  {S.MUTED}{rail}{S.R}  {' ' * len(lead)}{row}")
        if cut:
            print(f"     {S.GRAY}cut to fit - Ctrl+O at the prompt shows it whole{S.R}")


# Lines of a `!` command's output shown under it - live, redrawn or loaded;
# Ctrl+O shows the rest.
SHELL_LINES = 5


def _fmt_tool_result(name: str, result: str, max_lines: int | None = None, ref=None):
    """A tool's result under its call: cut to 600 characters, or to `max_lines` lines.

    `max_lines` is for the person's own `!` command, whose output they asked
    for and mostly glance at; Ctrl+O shows all of it either way. `ref` is as
    for `_fmt_tool_call`.
    """
    if config.SUBAGENT_QUIET:
        return
    ref = transcript.result(name, result) or ref
    with _tagged(ref, "result" if max_lines is None else "shell", name, result):
        _draw_tool_result(name, result, max_lines)


def _draw_tool_result(name: str, result: str, max_lines: int | None):
    max_preview = 600
    if max_lines is not None:
        lines = result.rstrip("\n").split("\n")
        hidden = len(lines) - max_lines
        preview = "\n".join(lines[:max_lines])
        # A few very long lines would flood the screen as surely as many short ones.
        cut = len(preview) > max_lines * 400
        preview = preview[:max_lines * 400]
        footer = (f"{S.GRAY}… {hidden} more line{'s' if hidden != 1 else ''} · "
                  f"Ctrl+O shows all of it{S.R}" if hidden > 0
                  else f"{S.GRAY}… {len(result):,} chars total · Ctrl+O shows all of it{S.R}"
                  if cut else "")
    elif len(result) > max_preview:
        preview = result[:max_preview]
        footer = f"{S.GRAY}… {len(result):,} chars total · Ctrl+O shows all of it{S.R}"
    else:
        preview = result
        footer = ""

    lines = preview.split("\n")
    print(f"  {S.MUTED}│{S.R}")
    for line in lines:
        # Every row gets the rail, including the ones a long line runs on to.
        for row in config.wrap_cells(line, tw() - 6):
            print(f"  {S.MUTED}│{S.R}  {row}")
    if footer:
        print(f"  {S.MUTED}│{S.R}  {footer}")
    print(f"  {S.MUTED}│{S.R}")
    # Anchored, not searched. Every failure this harness produces puts its
    # marker at the front - `tools._name_the_failure`, `_commit_if_changed` and
    # `deepthink` all decide the same way - so a result that merely *contains*
    # "[Error]" is a result, not a failure: a page `get_url` fetched that
    # discusses one, a file whose source raises one, a `run_cmd` grep that
    # matched the word. Searching the whole body put a red "error" under output
    # that was perfectly good, and did it more often the better the tool worked.
    moved = re.match(r"\[Background\] '[^']*' is still running and was moved to the "
                     r"background as job (\w+)", result)
    if moved:
        print(f"  {S.INFO}╰─ running in background ({moved.group(1)}){S.R}")
    elif result.startswith(config.TOOL_ERROR_PREFIX):
        print(f"  {S.ERR}╰─ error{S.R}")
    elif result.startswith(config.TOOL_REFUSAL_PREFIX):
        # A refusal is not a failure and not a success: a deny rule, a read-only
        # stage or a declined prompt each stopped the tool before it ran. Only
        # "User denied" was recognised here before, so the rest reported "done"
        # under output saying plainly that nothing had been done.
        print(f"  {S.WARN}╰─ refused{S.R}")
    else:
        print(f"  {S.OK}╰─ done{S.R}")


def _fmt_setting(value) -> str:
    if value is None:
        return "(unset)"
    if isinstance(value, bool):
        return "on" if value else "off"
    if isinstance(value, list):
        return ", ".join(str(v) for v in value) or "(none)"
    if isinstance(value, str):
        return value or '""'
    return f"{value:,}" if isinstance(value, int) else str(value)


def _show_settings(only: str = "") -> None:
    """`/set`: what can be changed, what it is, and what it started as.

    Grouped by the prefix the names already carry, because sixty settings in
    one alphabetical column is a list nobody reads to the end of. A value that
    is no longer the default is marked and shows what it was - that line is the
    whole reason a person opens this rather than reading `config.py`.
    """
    settings = config.settable()
    if only:
        only = only.strip().upper()
        if only not in settings:
            print(f"  {S.ERR}✗ '{only}' is not a setting.{S.R} "
                  f"{S.GRAY}/set on its own lists them.{S.R}\n")
            return
        settings = {only: settings[only]}

    changed = config.saved_settings()
    defaults = config.defaults()

    def family(name: str) -> int:
        """How many settings share this one's first word - itself included.

        `DEEPTHINK` and `DEEPTHINK_MAX_PASSES` are one subject and were counted
        as two loners, because only names with something *after* the prefix
        were counted. The bare name is a member of its own family.
        """
        prefix = name.split("_")[0]
        return sum(1 for other in settings
                   if other == prefix or other.startswith(prefix + "_"))

    groups: dict = {}
    for name, value in settings.items():
        # A first word shared by one setting is not a group, it is a name.
        key = name.split("_")[0] if family(name) > 1 else ""
        groups.setdefault(key, []).append((name, value))

    print(f"\n  {S.BOLD}{S.ACCENT}Settings{S.R}  "
          f"{S.GRAY}/set <NAME> <value>  ·  /set <NAME> default{S.R}")
    print(f"  {_hr(width=60)}")
    width = max((len(n) for n in settings), default=10)
    for key in sorted(groups, key=lambda k: (k == "", k)):
        rows = groups[key]
        if not only:
            # The leftovers get a heading of their own. Without one they were
            # printed straight under the last group's rows, which put a dozen
            # settings that have nothing to do with the scratch VM under `vm` -
            # the heading above them was the only thing saying otherwise.
            print(f"  {S.MUTED}{key.lower() if key else 'everything else'}{S.R}")
        for name, value in rows:
            mark = f"{S.OK}•{S.R}" if name in changed else " "
            was = (f"  {S.MUTED}(was {_fmt_setting(defaults.get(name))}){S.R}"
                   if name in changed else "")
            print(f"  {mark} {S.GRAY}{name:<{width}}{S.R}  "
                  f"{S.WHITE}{_fmt_setting(value)}{S.R}{was}")
    said = f"{len(changed)} changed, saved" if changed else "All at their defaults. Changes are saved"
    print(f"\n  {S.MUTED}{said} in {config.SETTINGS_FILE} "
          f"(the sidebar's in {os.path.basename(config.SIDEBAR_FILE)}){S.R}")
    print()


# What was typed while a reply streamed (`watch_keys`): the next prompt opens
# with it, as it did when the terminal held it.
typed_ahead = ""
_pasting = None               # what has come of a paste the terminal marks, until its end
_burst_until = 0.0            # an unmarked one may still be coming, until then
BURST = 0.15                  # seconds between two reads of one paste, at most

# Lines typed and sent with Enter while a turn ran: the turn hands them to the
# model before its next request (`llm_client.chat_turn`), or, if it ends
# first, they are sent as the next prompt (`app._read_line`).
steered: list = []


def _command(line: str) -> bool:
    """Whether a queued line is the person's command (`!ls`, `/compact`),
    not something said to the model."""
    from aetheris import config
    return line.startswith((str(config.SHELL_PREFIX or "!"), "/"))


def take_steered(commands: bool = True) -> list:
    """The queued lines up to the first command. A command comes out alone,
    and only when it is first: joined to the lines after it, they ran as part
    of the shell command. `commands=False` (mid-turn) never takes one - it
    waits to run as a prompt of its own."""
    if steered and _command(steered[0]):
        count = 1 if commands else 0
    else:
        count = next((i for i, line in enumerate(steered) if _command(line)), len(steered))
    lines, steered[:] = steered[:count], steered[count:]
    return lines

# Esc stops a turn the way Ctrl+C does - but only where Ctrl+C would (`app`
# says where), and the stopped turn says so rather than how to quit.
can_stop = lambda: False      # noqa: E731 - replaced by `app`
escaped = False

_ESCAPES = None


def _pasted(text: str) -> None:
    """A paste into the box: text, as at the prompt - none of its lines is sent
    or run - and shown as its size when it is long."""
    global typed_ahead
    from aetheris import promptkeys
    text = config._TERMINAL_CODES.sub("", text).replace("\r\n", "\n").replace("\r", "\n").strip("\n")
    text = "".join(char for char in text if char >= " " or char in "\n\t")
    typed_ahead += promptkeys.paste_label(text) if promptkeys.is_long(text) else text


def _typed(text: str, on_ctrl_o, on_escape=None) -> None:
    """Act on what was read from the keyboard: the keys, and what was pasted."""
    global _pasting, _burst_until
    import time
    while text:
        if _pasting is not None:
            inside, end, text = text.partition("\x1b[201~")
            _pasting += inside
            if end:
                whole, _pasting = _pasting, None
                _pasted(whole)
            continue
        keys, start, text = text.partition("\x1b[200~")
        late = re.fullmatch(r"([^\r\n]*)[\r\n]+([^\r\n])", keys)
        if late and config.cell_width(late[2]) == 2:
            # An input method that ends the syllable it was composing on Enter,
            # and hands it over behind the Enter.
            keys = f"{late[1]}{late[2]}\r"
        # A terminal that marks no paste (`typebox` asks it to): lines that come
        # at once, or right behind such lines, were not typed.
        if re.search(r"[\r\n][^\r\n]", keys) or (keys and time.monotonic() < _burst_until):
            _burst_until = time.monotonic() + BURST
            _pasted(keys)
        elif keys:
            _keyed(keys, on_ctrl_o, on_escape)
        if start:
            _pasting = ""


def _keyed(text: str, on_ctrl_o, on_escape=None) -> None:
    global typed_ahead, _ESCAPES
    from aetheris import promptkeys, toolspin
    if _ESCAPES is None:
        _ESCAPES = re.compile(r"\x1b(\[[0-9;?]*[ -/]*[@-~]|O.|.)?", re.DOTALL)
    escape, shift_tabs = False, 0

    def sequence(match):
        nonlocal escape, shift_tabs
        # A lone Esc is the key; with more after it, an arrow or Alt+key.
        escape = escape or match.group(0) == "\x1b"
        shift_tabs += match.group(0) == "\x1b[Z"
        return ""
    for char in _ESCAPES.sub(sequence, text):
        if char == "\x0f":
            on_ctrl_o()
        elif char in ("\x7f", "\x08"):
            block = next((label for label in promptkeys._pastes if typed_ahead.endswith(label)), " ")
            typed_ahead = typed_ahead[:-len(block)]
        elif char in ("\r", "\n"):
            if typed_ahead.strip():
                steered.append(promptkeys.expand_pastes(typed_ahead).strip())
                when = ("it runs once this turn is over" if _command(steered[-1])
                        else "the model reads it before its next step")
                shown = " ".join(typed_ahead.split())
                spinning = toolspin.turning()
                sys.stdout.write("\r\033[K")
                print(f"  {S.USER_CLR}↪ queued:{S.R} {S.WHITE}{shown[:100]}{S.R} "
                      f"{S.MUTED}- {when}{S.R}")
                if spinning:          # what is printed stops it, and the tool goes on
                    toolspin.resume(again=False)
            typed_ahead = ""
        elif char >= " " or char == "\t":
            typed_ahead += char
    if shift_tabs:
        # Shift+Tab moves the mode at once, as at the prompt: the next tool
        # call is asked about, or not, under the new one.
        from aetheris import modes
        for _ in range(shift_tabs):
            modes.cycle()
        from aetheris import typebox
        if not typebox.shown():               # the box says it, under the line
            sys.stdout.write("\r\033[K")
            print(modes.status_line())
    if escape and on_escape is not None:
        on_escape()


def _watch_console(loop, on_ctrl_o, on_escape):
    """Windows: the console holds keys unechoed until read, so poll it."""
    import msvcrt
    handle = [None]

    def poll():
        while msvcrt.kbhit():
            key = msvcrt.getwch()
            if key in ("\x00", "\xe0"):
                # The second half of an arrow key - or of Shift+Tab, which
                # the console sends as 0 then 15.
                if msvcrt.getwch() == "\x0f" and key == "\x00":
                    _typed("\x1b[Z", on_ctrl_o, on_escape)
                continue
            _typed(key, on_ctrl_o, on_escape)
        handle[0] = loop.call_later(0.05, poll)

    handle[0] = loop.call_later(0.05, poll)
    return lambda: handle[0].cancel()


_SAID_BACKGROUND = re.compile(r"\x1b\]11;rgba?:([0-9a-fA-F]+)/([0-9a-fA-F]+)/([0-9a-fA-F]+)"
                              r"[^\x07\x1b]*(?:\x07|\x1b\\)")
_SAID_DEVICE = re.compile(r"\x1b\[\?[0-9;]*c")


def light_background() -> bool:
    """Whether the terminal's background is light, as the terminal says (OSC 11).

    `\\033[c`, which every terminal answers, is asked right behind it, so one
    that does not know the first question is not waited for. What was typed
    meanwhile is kept for the prompt. Where the terminal does not say,
    `COLORFGBG` is believed, and without that it is dark.
    """
    # shortcut: a Windows console is never asked, only COLORFGBG read; ask it
    # through msvcrt when someone uses a light one.
    said = ""
    try:
        if sys.stdin.isatty() and sys.stdout.isatty():
            import select
            import termios
            import time
            fd = sys.stdin.fileno()
            before, quiet = termios.tcgetattr(fd), termios.tcgetattr(fd)
            quiet[3] &= ~(termios.ICANON | termios.ECHO)
            quiet[6][termios.VMIN], quiet[6][termios.VTIME] = 1, 0
            data, give_up = b"", time.monotonic() + 1
            termios.tcsetattr(fd, termios.TCSANOW, quiet)
            try:
                sys.stdout.write("\033]11;?\033\\\033[c")
                sys.stdout.flush()
                while not _SAID_DEVICE.search(data.decode("utf-8", "ignore")):
                    if not select.select([fd], [], [], max(0, give_up - time.monotonic()))[0]:
                        break
                    more = os.read(fd, 1024)
                    if not more:
                        break
                    data += more
            finally:
                termios.tcsetattr(fd, termios.TCSANOW, before)
            said = data.decode("utf-8", "ignore")
    except Exception:
        pass                  # no terminal to ask is not a failure
    found = _SAID_BACKGROUND.search(said)
    typed = _SAID_DEVICE.sub("", _SAID_BACKGROUND.sub("", said))
    if typed:
        # A line already sent with Enter goes out as the first prompt, as it
        # did when the terminal held it.
        _typed(typed, lambda: None)
    if found:
        red, green, blue = (int(part, 16) / (16 ** len(part) - 1) for part in found.groups())
        return 0.299 * red + 0.587 * green + 0.114 * blue > 0.5
    ground = os.environ.get("COLORFGBG", "").rpartition(";")[2]
    return ground == "7" or (ground.isdigit() and 9 <= int(ground) <= 15)


def watch_keys(on_ctrl_o, on_escape=None):
    """Read the keyboard while a reply streams; returns the call that stops it.

    Nothing read the keys during a reply, so Ctrl+O did nothing until the
    prompt came back and everything typed was echoed into the answer. Here the
    echo is off, Ctrl+O and Esc are acted on at once, and the rest is kept for
    the next prompt. Ctrl+C is left to the terminal, so it still interrupts.
    With the box on screen (`typebox`) its reader has the keys, and acts here.
    """
    import threading
    from aetheris import typebox
    try:
        if (config.SUBAGENT_DEPTH
                or threading.current_thread() is not threading.main_thread()
                or not sys.stdin or not sys.stdin.isatty()):
            return lambda: None
        import asyncio
        loop = asyncio.get_running_loop()
        if typebox.active():
            return typebox.handling(
                ctrl_o=lambda: loop.call_soon_threadsafe(on_ctrl_o),
                escape=lambda: on_escape and loop.call_soon_threadsafe(on_escape))
        if config.CURRENT_OS == "Windows":
            return _watch_console(loop, on_ctrl_o, on_escape)
        import codecs
        import termios
        fd = sys.stdin.fileno()
        before = termios.tcgetattr(fd)
        quiet = termios.tcgetattr(fd)
        # IEXTEN too: with it on, macOS keeps Ctrl+O for itself.
        quiet[3] &= ~(termios.ICANON | termios.ECHO | termios.IEXTEN)
        quiet[6][termios.VMIN], quiet[6][termios.VTIME] = 1, 0
        termios.tcsetattr(fd, termios.TCSANOW, quiet)
    except Exception:
        return lambda: None   # no terminal to read is not a failure
    decoder = codecs.getincrementaldecoder("utf-8")("ignore")
    feed = _escape_aware(loop, lambda text: _typed(text, on_ctrl_o, on_escape))

    def readable():
        try:
            data = os.read(fd, 1024)
        except OSError:
            return
        feed(decoder.decode(data))

    try:
        loop.add_reader(fd, readable)
    except Exception:
        termios.tcsetattr(fd, termios.TCSADRAIN, before)   # not left without echo
        return lambda: None

    def stop():
        try:
            loop.remove_reader(fd)
            feed.cancel()
        finally:
            termios.tcsetattr(fd, termios.TCSADRAIN, before)
    return stop



_half = ""                    # the first half of a character the console gives in two


def whole_characters(keys: str) -> str:
    """What a Windows console gave, an emoji's two UTF-16 halves put together.
    A first half at the end is kept for the next call."""
    global _half
    keys, _half = _half + keys, ""
    if keys and "\ud800" <= keys[-1] <= "\udbff":
        keys, _half = keys[:-1], keys[-1]
    return keys.encode("utf-16-le", "surrogatepass").decode("utf-16-le", "replace")


def console_keys() -> str:
    """Windows: what was pressed since the last look, without waiting."""
    import msvcrt
    keys = ""
    while msvcrt.kbhit():
        key = msvcrt.getwch()
        if key in ("\x00", "\xe0"):     # an arrow or F-key: two codes
            if msvcrt.getwch() == "\x0f" and key == "\x00":
                keys += "\x1b[Z"          # Shift+Tab
            continue
        keys += key
    return whole_characters(keys)


def watch_move_key(on_ctrl_b):
    """Read the keyboard while a tool call waits; returns the call that stops it.

    A tool runs on the main thread, so the event loop `watch_keys` reads
    through is blocked meanwhile: a thread of its own reads here. Ctrl+B calls
    `on_ctrl_b`; anything else typed is kept for the next prompt, as during a
    reply. While a question is on screen (`_ASKING` held elsewhere) nothing is
    read, so its keys stay its own. Echo is off, Ctrl+C still interrupts.
    """
    import threading
    try:
        if (config.SUBAGENT_DEPTH
                or threading.current_thread() is not threading.main_thread()
                or not sys.stdin or not sys.stdin.isatty()):
            return lambda: None
    except Exception:
        return lambda: None
    from aetheris import typebox
    if typebox.active():
        return typebox.handling(ctrl_b=on_ctrl_b)
    done = threading.Event()

    def take(text: str) -> None:
        if "\x02" in text:
            on_ctrl_b()
        rest = text.replace("\x02", "")
        if rest:
            _typed(rest, lambda: None, None)

    if config.CURRENT_OS == "Windows":
        def watch():
            while not done.is_set():
                keys = ""
                if _ASKING.acquire(blocking=False):
                    try:
                        keys = console_keys()
                    finally:
                        _ASKING.release()
                if keys:
                    take(keys)
                done.wait(0.05)
        restore = lambda: None      # noqa: E731
    else:
        try:
            import codecs
            import select
            import termios
            fd = sys.stdin.fileno()
            before = termios.tcgetattr(fd)
            quiet = termios.tcgetattr(fd)
            quiet[3] &= ~(termios.ICANON | termios.ECHO)
            quiet[6][termios.VMIN], quiet[6][termios.VTIME] = 1, 0
            termios.tcsetattr(fd, termios.TCSANOW, quiet)
        except Exception:
            return lambda: None     # no terminal to read is not a failure
        decoder = codecs.getincrementaldecoder("utf-8")("ignore")

        def watch():
            while not done.is_set():
                # wait without the lock, so a question can take it at any moment
                try:
                    if not select.select([fd], [], [], 0.1)[0]:
                        continue
                except OSError:
                    return
                if not _ASKING.acquire(blocking=False):
                    done.wait(0.1)
                    continue
                try:
                    # a question may have read the keys since the wait ended
                    ready = select.select([fd], [], [], 0)[0]
                    data = os.read(fd, 1024) if ready else b""
                except OSError:
                    return
                finally:
                    _ASKING.release()
                if data:
                    take(decoder.decode(data))

        def restore():
            termios.tcsetattr(fd, termios.TCSADRAIN, before)

    reader = threading.Thread(target=watch, name="move-key", daemon=True)
    reader.start()

    def stop():
        done.set()
        reader.join(1)
        restore()
    return stop

# The start of an escape sequence at the very end of a read: over ssh or tmux
# an arrow key can arrive as `\x1b` then `[A`, and taken alone the first half
# is the Esc key - the turn stopped, and `[A` typed into the next prompt.
_UNFINISHED = None
ESCAPE_WAIT = 0.05      # seconds a trailing Esc waits for the rest of its sequence


def _escape_aware(loop, deliver):
    """`deliver`, holding back an escape sequence a read ended in the middle of.

    Held until the next read or `ESCAPE_WAIT`, whichever is first; then a lone
    `\x1b` is the Esc key, as before. `.cancel()` drops what is held.
    """
    global _UNFINISHED
    import re
    if _UNFINISHED is None:
        _UNFINISHED = re.compile(r"\x1b(?:\[[0-9;?]*[ -/]*|O)?\Z")
    held, timer = [""], [None]

    def flush():
        timer[0] = None
        text, held[0] = held[0], ""
        if text:
            deliver(text)

    def feed(text):
        if timer[0] is not None:
            timer[0].cancel()
            timer[0] = None
        text, held[0] = held[0] + text, ""
        tail = _UNFINISHED.search(text)
        if tail:
            held[0], text = text[tail.start():], text[:tail.start()]
            timer[0] = loop.call_later(ESCAPE_WAIT, flush)
        if text:
            deliver(text)

    def cancel():
        if timer[0] is not None:
            timer[0].cancel()
        held[0] = ""
    feed.cancel = cancel
    return feed


def take_typed_ahead() -> str:
    global typed_ahead
    text, typed_ahead = typed_ahead, ""
    return text


def _set_aside_type_ahead() -> bool:
    """Empty the keyboard buffer before a question. True if it held something.

    Typing while the model works already works: the box keeps the line
    (`typebox`), or the terminal does and the next prompt picks it up. What it
    must not do is *answer* something. A question asked in the middle of a turn - approve this command, pick one
    of these - would otherwise be handed whatever sentence the person happened
    to be typing at the moment it appeared, and they would never see it asked.

    So the buffer is emptied first and the caller says so. Losing a half-typed
    sentence is a small price; approving a `delete_file` with it is not.
    """
    try:
        if not sys.stdin or not sys.stdin.isatty():
            return False
    except Exception:
        return False
    try:
        if config.CURRENT_OS == "Windows":
            import msvcrt
            found = False
            while msvcrt.kbhit():
                msvcrt.getwch()
                found = True
            return found
        import select
        import termios
        found = bool(select.select([sys.stdin], [], [], 0)[0])
        termios.tcflush(sys.stdin.fileno(), termios.TCIFLUSH)
        return found
    except Exception:
        return False          # no terminal to flush is not a failure


# ---------------------------------------------------------------------------
# /btw - an answer in a panel of its own
# ---------------------------------------------------------------------------

BTW_DISMISS = "Esc dismisses · f keeps it"
_DISMISS_KEYS = ("\x1b", "\r", "\n", " ", "q", "\x03")
# `f` for "follow on from it": the aside joins the conversation instead.
_KEEP_KEYS = ("f", "F")


def _pad(row: str, width: int) -> str:
    """`row` padded with spaces to `width` cells, colour codes counted as none."""
    used = sum(config.cell_width(c) for c in config._ESCAPE.sub("", row))
    return row + " " * max(0, width - used)


def btw_panel(question: str, answer: str, reached=(), dismiss: bool = True) -> list[str]:
    """The rows of a `/btw` answer, drawn as a panel apart from the conversation.

    An aside printed like any other answer reads like any other answer: it
    sits in the scrollback between two turns as though it were one. Boxed,
    titled and dismissed, it reads as what it is - a question asked on the
    side, which the conversation never saw.
    """
    from aetheris.renderer import _render_line, fit_rows

    inner = max(20, tw() - 6)
    edge = S.ACCENT
    rows = [f"  {edge}╭─ {S.BOLD}/btw{S.R}{edge} {'─' * max(1, inner - 5)}╮{S.R}"]

    def boxed(text: str) -> str:
        return f"  {edge}│{S.R} {_pad(text, inner)}{S.R} {edge}│{S.R}"

    for line in config.wrap_cells(question.strip() or " ", inner, by_word=True):
        rows.append(boxed(f"{S.USER_CLR}{line}{S.R}"))
    rows.append(f"  {edge}├{'─' * (inner + 2)}┤{S.R}")

    body = answer.strip("\n") or f"{S.GRAY}(no answer){S.R}"
    in_code = in_latex = False
    # Rendered against the inside of the box: the renderer draws a code
    # block's border out to `tw`, and the two-cell margin it adds is the box's.
    with config.narrowed(inner + 2):
        for line in body.split("\n"):
            rendered, out_code, in_latex = _render_line(line, in_code, in_latex)
            for piece in rendered.split("\n"):
                piece = piece[2:] if piece.startswith("  ") else piece
                cut = ([piece] if in_code or out_code
                       else [row for row, _ in fit_rows(piece, inner)])
                for row in cut:
                    rows.append(boxed(row))
            in_code = out_code
    if reached:
        rows.append(boxed(f"{S.GRAY}◆ It reached for {', '.join(reached)} - "
                          f"/btw runs no tools.{S.R}"))
    foot = f" {BTW_DISMISS} " if dismiss else " not kept in the conversation "
    rows.append(f"  {edge}╰─{S.MUTED}{foot}{S.R}{edge}"
                f"{'─' * max(1, inner + 1 - len(foot))}╯{S.R}")
    return rows


def _panel_key(key: str) -> str:
    if key in _KEEP_KEYS:
        return "keep"
    if key in _DISMISS_KEYS:
        return "dismiss"
    return ""


def wait_for_panel_key() -> str:
    """Wait for a key that closes the panel: "dismiss", "keep" (`f`), or "" for no keyboard.

    Read a key at a time, with the terminal's echo and its Ctrl+C turned off
    for as long as it waits: a dismissed panel must not leave the key that
    dismissed it on the next prompt, and Ctrl+C here means "close it", not
    "stop the program".
    """
    try:
        if not sys.stdin or not sys.stdin.isatty():
            return ""
    except Exception:
        return ""
    pressed = ""
    try:
        if config.CURRENT_OS == "Windows":
            import msvcrt
            while not pressed:
                key = msvcrt.getwch()
                if key in ("\x00", "\xe0"):
                    msvcrt.getwch()          # the second half of an arrow key
                    continue
                pressed = _panel_key(key)
        else:
            import termios
            fd = sys.stdin.fileno()
            before = termios.tcgetattr(fd)
            quiet = termios.tcgetattr(fd)
            quiet[3] &= ~(termios.ICANON | termios.ECHO | termios.ISIG)
            quiet[6][termios.VMIN], quiet[6][termios.VTIME] = 1, 0
            termios.tcsetattr(fd, termios.TCSANOW, quiet)
            try:
                while not pressed:
                    pressed = _panel_key(os.read(fd, 1).decode("utf-8", "ignore"))
            finally:
                termios.tcsetattr(fd, termios.TCSADRAIN, before)
    except Exception:
        return ""             # a terminal that cannot be read is not waited on
    # An arrow key arrives as Esc and two more bytes; only the Esc was read.
    _set_aside_type_ahead()
    return pressed


def wait_to_dismiss() -> bool:
    """Wait for the panel to be closed, either way. False when there is no keyboard."""
    return bool(wait_for_panel_key())


# True while code that catches its own Ctrl+C is holding the thread: a question
# waiting on an answer, a pairing code waiting to be approved. `app`'s Ctrl+C
# handler reads it - that is somewhere a Ctrl+C is listened for, whatever
# started it, so it is raised there rather than put off.
listening = False


@contextlib.contextmanager
def hearing_ctrl_c():
    """Mark the code inside as catching `KeyboardInterrupt` itself. What does is
    a question, so it has the terminal to itself (`typebox.aside`)."""
    global listening
    from aetheris import typebox
    before, listening = listening, True
    try:
        with typebox.aside():
            yield
    finally:
        listening = before


def ask_the_driver(title: str, details, choices, prompt: str,
                   free_text: bool = False, secret: bool = False,
                   timeout: float = 0, fold=None) -> str | None:
    """`timeout` seconds without an answer is no answer (None), as end of input is.
    `fold` is a box on screen that Ctrl+O opens while this is asked."""
    if _given_up():
        return None
    from aetheris import hooks
    hooks.notify(title)          # Notification hooks: something is waiting for the person
    with config.speaking():
        try:
            answer = _ask_the_driver(title, details, choices, prompt, free_text, secret, timeout, fold)
        except _GivenUp:
            return None
    return None if _given_up() else answer


def _timed_input(prompt: str, deadline: float) -> str | None:
    """`input(prompt)` that gives up at `deadline` (time.monotonic): None then.
    EOFError at end of input, `_GivenUp` when the sub-agent asking is stopped.

    Only at a terminal. Piped input is read by `input()` as before: Python's
    own buffer may already hold the next line, which a wait on the file
    descriptor cannot see, and it would be taken for the end of input.

    At a terminal the line is read a byte at a time once it is there, never
    through `sys.stdin`'s buffer, and every byte is waited for against the
    same deadline. The prompt goes straight to the terminal, as `input()`'s
    does: `screen.typed` is what records it.
    """
    import time
    out = sys.__stdout__ or sys.stdout
    if os.name == "nt":
        return _timed_input_windows(prompt, deadline, out)
    try:
        fd = sys.stdin.fileno()
        console = os.isatty(fd)
    except (AttributeError, OSError, ValueError):
        console = False
    if not console:
        return input(prompt)
    import select
    out.write(prompt)
    out.flush()
    data = b""
    while not data.endswith(b"\n"):
        left = deadline - time.monotonic()
        if left <= 0:
            try:
                import termios
                termios.tcflush(fd, termios.TCIFLUSH)   # half a line typed is not an answer
            except Exception:
                pass
            out.write("\n")
            out.flush()
            return None
        if _given_up():
            raise _GivenUp
        if not select.select([fd], [], [], min(left, 0.1))[0]:
            continue
        chunk = os.read(fd, 1)
        if not chunk:
            if data:
                break
            raise EOFError
        data += chunk
    return data.decode("utf-8", "replace").rstrip("\r\n")


def _timed_input_windows(prompt: str, deadline: float, out) -> str | None:
    """The console's keys until Enter or `deadline`; no console falls back to `input()`."""
    import time
    try:
        import msvcrt
        console = sys.stdin.isatty()
    except (ImportError, AttributeError, ValueError):
        console = False
    if not console:
        return input(prompt)

    def show(text: str) -> None:
        try:
            out.write(text)
            out.flush()
        except (UnicodeEncodeError, OSError, ValueError):
            pass

    show(prompt)
    typed = []
    while time.monotonic() < deadline:
        if _given_up():
            raise _GivenUp
        if not msvcrt.kbhit():
            time.sleep(0.05)
            continue
        key = msvcrt.getwch()
        if key in ("\r", "\n"):
            show("\n")
            return "".join(typed)
        if key == "\x03":
            raise KeyboardInterrupt
        if key in ("\x00", "\xe0"):
            msvcrt.getwch()                     # an arrow or a function key: two codes
        elif key == "\x08":
            if typed:
                gone = typed.pop()
                cells = max(1, config.cell_width(gone))     # a Hangul syllable is two
                show("\b" * cells + " " * cells + "\b" * cells)
        elif key >= " ":
            typed.append(key)
            show(key)
    while msvcrt.kbhit():                       # half a line typed is not an answer
        msvcrt.getwch()
    show("\n")
    return None


def _skip_sequence(next_key) -> str | None:
    """Read past the rest of an escape sequence; return a key that was not one.

    After ESC: `[` starts a CSI sequence (arrows, Delete, bracketed-paste
    markers), which runs to a final byte in @..~; `O` starts an SS3 one (arrows
    and F1-F4 on some terminals), one character long. Anything else means Esc
    was pressed on its own, and the key after it is an ordinary one.
    """
    key = next_key()
    if key == "[":
        while key and not ("@" <= key <= "~" and key != "["):
            key = next_key()
        return None
    if key == "O":
        next_key()
        return None
    return key


def _collect_secret(next_key, out, windows: bool = False) -> str:
    """Read keys up to Enter, showing a `*` for each one kept.

    `next_key` gives one character at a time, "" at end of input. Backspace
    takes one back; cursor and function keys are dropped - an ESC sequence
    on a terminal, a NUL or 0xE0 prefix and its scan code from Windows'
    `getwch` - so none of them ends up inside the key.
    """
    typed = []
    while True:
        key = next_key()
        if key == "\x1b":
            key = _skip_sequence(next_key)
            if key is None:
                continue
        elif windows and key in ("\x00", "\xe0"):
            next_key()
            continue
        if key in ("", "\x04"):
            # Even mid-key: half a key handed back as typed would replace one that worked.
            raise EOFError
        if key in ("\r", "\n"):
            break
        if key == "\x03":
            raise KeyboardInterrupt
        if key in ("\x7f", "\x08"):
            if typed:
                typed.pop()
                out.write("\b \b")
        elif key >= " ":
            typed.append(key)
            out.write("*")
        out.flush()
    out.write("\n")
    out.flush()
    return "".join(typed)


def _tty_keys(fd: int):
    """One character at a time from a terminal in cbreak mode."""
    import codecs
    decoder = codecs.getincrementaldecoder("utf-8")("replace")

    def next_key() -> str:
        while True:
            data = os.read(fd, 1)
            if not data:
                return ""
            text = decoder.decode(data)
            if text:
                return text
    return next_key


def _read_secret(prompt: str) -> str:
    """A line typed as `****`, so a key is never on the screen.

    Not on the screen means not in the scrollback, not in `screen`'s rows that
    Ctrl+O and the wheel draw again, and not over the shoulder. The prompt and
    the stars go straight to the terminal, past the recorder and the remote's
    mirror, the way `input`'s echo does.
    """
    if not sys.stdin.isatty():
        # A pipe - a script or a test - has no keys to hide.
        sys.stdout.write(prompt)
        sys.stdout.flush()
        line = sys.stdin.readline()
        if not line:
            raise EOFError
        return line.rstrip("\r\n")
    out = sys.__stdout__
    if os.name == "nt":
        import msvcrt
        out.write(prompt)
        out.flush()
        return _collect_secret(msvcrt.getwch, out, windows=True)
    import termios
    import tty
    fd = sys.stdin.fileno()
    saved = termios.tcgetattr(fd)
    try:
        # No echo and no line buffering; Ctrl+C still raises, as at `input`.
        # Set before the prompt is shown, and without the default flush: a key
        # pasted the moment the prompt appears would otherwise be echoed in
        # the clear and then thrown away.
        tty.setcbreak(fd, termios.TCSANOW)
        out.write(prompt)
        out.flush()
        return _collect_secret(_tty_keys(fd), out)
    finally:
        termios.tcsetattr(fd, termios.TCSADRAIN, saved)


def _ask_the_driver(title: str, details, choices, prompt: str,
                    free_text: bool = False, secret: bool = False,
                    timeout: float = 0, fold=None) -> str | None:
    """One question, put to whoever is actually driving this turn.

    Every blocking question in the harness ends up here, which is the point:
    a turn started from a phone that then stops at "Allow? [y/n]" on a screen
    nobody is looking at is a turn that has hung, and there is no good way to
    find that out from the phone. So the question follows the driver. It is
    still printed on the terminal either way - the person at this keyboard
    should see what is being asked and what came back, even when they are not
    the one answering.

    `None` means nobody answered: end of input, or a remote that let the
    question expire. Every caller reads that as a no. Ctrl+C is *not* that -
    it is the person interrupting the program rather than answering it, so it
    is raised on through and each caller goes on treating it as it did.

    A question with fixed `choices` and no `free_text` is asked again until
    the answer is one of them: a slip of the finger is not a no.
    """
    from aetheris import remote
    if remote.driven():
        print(f"  {S.MUTED}⇢ asked the remote, which is driving this turn…{S.R}")
        with hearing_ctrl_c():
            answer = remote.ask(title, details, choices, free_text=free_text,
                                timeout=timeout)
        if not answer:
            print(f"  {S.WARN}⇠ the remote did not answer{S.MUTED} - taking that "
                  f"as no.{S.R}")
            return None
        print(f"  {S.MUTED}⇠ the remote answered {S.GRAY}{answer}{S.R}")
        return answer
    if _set_aside_type_ahead():
        print(f"  {S.MUTED}◆ what you were typing was set aside - this question "
              f"takes an answer of its own.{S.R}")
    keys = [] if free_text else [c[0].lower() for c in choices
                                 if isinstance(c, (tuple, list)) and c]
    from aetheris import screen, sidebar, subagent
    import time
    deadline = time.monotonic() + timeout if timeout else math.inf      # one time for the question
    in_steps = timeout or subagent.CANCEL.get() is not None     # `input` could not be called off
    while True:
        try:
            with hearing_ctrl_c(), sidebar.aside():
                if fold is not None:
                    answer = _foldable_input(prompt, fold)
                elif in_steps and not secret:
                    answer = _timed_input(prompt, deadline)
                else:
                    answer = _read_secret(prompt) if secret else input(prompt)
            if answer is None:
                screen.typed(prompt, "")
                print(f"  {S.WARN}⚠ No answer in {int(timeout)}s - that is a no.{S.R}")
                return None
        except EOFError:
            print()
            # Said, or `-p` without --auto-allow refuses every guarded tool and
            # the only trace is the model reporting that "the user" said no.
            hint = (" -p runs it with --auto-allow, or an allow rule in "
                    ".permissions.json lets it through."
                    if isinstance(sys.stdout, config.HeadlessOutput) else "")
            print(f"  {S.WARN}⚠ No answer - input is closed, so that is a no.{hint}{S.R}")
            UNANSWERED.set(True)
            return None
        # `input` writes its prompt and the terminal echoes the answer, neither
        # through `sys.stdout`: the row they left is told to `screen` by hand.
        screen.typed(prompt, "*" * len(answer) if secret else answer)
        if not keys or answer.strip().lower() in keys:
            return answer.strip()
        spoken = ", ".join(keys[:-1]) + f" or {keys[-1]}" if len(keys) > 1 else keys[0]
        print(f"  {S.ERR}Answer {spoken}.{S.R}")


def _approval_prompt(action_label: str, details: list[tuple[str, str]], rule: str = "",
                     **extra) -> bool | str:
    """True or False - or "hunks" when `hunks=True` offered that and it was picked.

    A yes puts the tool's spinner back: the question stopped it, and the slow
    part of the tool is what comes next."""
    answer = _decide_approval(action_label, details, rule, **extra)
    if answer:
        from aetheris import toolspin
        toolspin.resume()
    return answer


def _decide_approval(action_label: str, details: list[tuple[str, str]], rule: str = "",
                     **extra) -> bool | str:
    # A permission rule already said yes, or /automode is on.
    if config.AUTO_ALLOW or config.POLICY_AUTO_ALLOW:
        return True
    calling = CALLING.get()
    if calling:
        # Claude Code's PermissionRequest: a hook may answer the question
        # before anybody is asked - in the background and under -p as well.
        from aetheris import hooks
        decided = hooks.run_event("PermissionRequest", {}, *calling)
        hooks.say(decided)
        if decided.block:
            HOOK_DENIAL.set(decided.reason)
            if decided.stop:
                hooks._halt = decided.reason
            return False
        if decided.permission == "allow":
            return True
    if config.UNATTENDED:
        # A background sub-agent: the prompt box belongs to the conversation,
        # so there is nobody to ask, and that is a no.
        UNANSWERED.set(True)
        return False
    from aetheris import typebox
    # The whole box of the question, not only its answer: where its rows are on
    # the terminal is worked out from the bottom row.
    with _ASKING, typebox.aside(), config.speaking():     # under -p the box is all that is shown
        # Another's question may have been open until now, and Ctrl+C its answer.
        return False if _given_up() else _ask_approval(action_label, details, rule, **extra)


def _can_unfold() -> bool:
    """Whether a box cut short could be opened: there are keys to press for it,
    and what is on screen is on record, to be drawn again in place."""
    from aetheris import remote, screen
    try:
        return bool(sys.stdin and sys.stdin.isatty()) and screen.recording() \
            and not remote.driven()
    except (AttributeError, ValueError):
        return False


class DrawnAbove(str):
    """A detail of a question that the terminal already shows above the box: the
    diff of a change. A remote approver gets it with the rest."""


class _Fold:
    """The box of an approval, its long parts cut to fit until they are asked for.

    What is being said yes to is never cut silently: a command cut to "..." once
    hid its end, `&& rm -rf ...` included. So the first and the last rows stay,
    the row between them counts what is not shown, and Ctrl+O or a click on the
    box opens it in place, and closes it again. Where no key could open it, the
    whole of it is drawn.
    """

    TAIL = 2                    # rows kept from the end, where a surprise would be put

    def __init__(self, details: list):
        from aetheris import screen
        self.details, self.long, self.open = details, False, not _can_unfold()
        self.mouse = os.name != "nt" and bool(config.MOUSE_SELECT)
        self.at = screen.written()
        self.draw()
        self.rows = screen.written() - self.at

    def draw(self) -> None:
        w = max(40, tw() - 8)
        most = max(6, config.th() // 3)         # rows one part may take while folded
        edge = f"{S.WARN}│{S.R}"
        print(f"  {S.WARN}╭{'─' * w}╮{S.R}")
        for label, value in self.details:
            # Measured as `wrap_cells` measures, or a row it wrapped is padded by
            # another count: a combining accent pushed the border out.
            label_w = sum(config.cell_width(char) for char in label)
            room = max(20, w - label_w - 5)
            rows = [(row, "") for line in value.split("\n")
                    for row in (config.wrap_cells(line, room) or [""])]
            over = len(rows) - most
            if over > 1:                        # one row more is no reason to cut
                self.long = True
                how = "Ctrl+O or click" if self.mouse else "Ctrl+O"
                if not self.open:
                    head = most - self.TAIL - 1
                    note = f"… {len(rows) - head - self.TAIL} more lines · {how}"
                    rows = rows[:head] + [(note[:room], S.WARN)] + rows[-self.TAIL:]
                elif _can_unfold():
                    rows.append((f"· {how} folds this"[:room], S.MUTED))
            for number, (row, colour) in enumerate(rows):
                pad = " " * max(0, w - 4 - label_w
                                - sum(config.cell_width(char) for char in row))
                lead = " " * (label_w + 2) if number else f"{S.GRAY}{label}:{S.R} "
                print(f"  {edge}  {lead}{colour}{row}{S.R if colour else ''}{pad}{edge}")
        print(f"  {S.WARN}╰{'─' * w}╯{S.R}")

    def toggle(self) -> None:
        from aetheris import screen
        self.open = not self.open
        drawn = screen.rows_of(self.draw)
        if screen.replace(self.at, self.rows, drawn, screen.terminal()):
            self.rows = len(drawn)
        else:                                   # gone from the record: drawn below instead
            print()
            self.at = screen.written()
            self.draw()
            self.rows = screen.written() - self.at

    def holds(self, y: int) -> bool:
        """Whether row `y` of the terminal, counted from 1, is one of the box's."""
        from aetheris import screen
        # The question is on the row after the last on record, or on the last
        # row of the terminal once there are more of them than fit.
        asked_on = min(len(screen.ledger.rows) + 1, config.th())
        top = asked_on - (screen.written() - self.at)
        return top <= y < top + self.rows


_MOUSE_ON, _MOUSE_OFF = "\x1b[?1000h\x1b[?1006h", "\x1b[?1000l\x1b[?1006l"
_CLICK = re.compile(r"\[<(\d+);\d+;(\d+)([Mm])")


@contextlib.contextmanager
def _unechoed():
    """The terminal handing over each key as it is pressed, and printing none."""
    try:
        import termios
        fd = sys.stdin.fileno()
        saved, keys = termios.tcgetattr(fd), termios.tcgetattr(fd)
    except Exception:           # Windows, or no terminal: nothing to set
        yield
        return
    # IEXTEN too: with it on, macOS keeps Ctrl+O for itself.
    keys[3] &= ~(termios.ICANON | termios.ECHO | termios.IEXTEN)
    keys[6][termios.VMIN], keys[6][termios.VTIME] = 1, 0
    try:
        termios.tcsetattr(fd, termios.TCSANOW, keys)
        yield
    finally:
        # Now, and not once what was written is read: on macOS that waits for a
        # terminal which does not read, and nothing here depends on the order.
        termios.tcsetattr(fd, termios.TCSANOW, saved)


def _question_keys():
    """What returns the next key pressed at the terminal, one character a call,
    and raises `_GivenUp` when the sub-agent asking is stopped meanwhile."""
    if os.name == "nt":
        import msvcrt
        import time
        read = msvcrt.getwch

        def pressed() -> bool:
            return msvcrt.kbhit() or time.sleep(0.05)
    else:
        import select
        fd = sys.stdin.fileno()
        read = _tty_keys(fd)

        def pressed() -> bool:
            return bool(select.select([fd], [], [], 0.1)[0])

    def next_key() -> str:
        while not _given_up():
            if pressed():
                return read()
        raise _GivenUp
    return next_key


def _sequence(next_key) -> str:
    """The rest of an escape sequence, after its Esc. A lone Esc takes the next
    key with it, which is then all that comes back."""
    text = next_key()
    if text in ("[", "O"):
        while True:
            key = next_key()
            text += key
            if not key or "@" <= key <= "~":
                break
    return text


def _foldable_input(prompt: str, fold: _Fold) -> str:
    """`input(prompt)` while a box cut short is on screen: Ctrl+O, or a click on
    the box, opens and folds it, and the question is asked again under it."""
    from aetheris import screen
    out = screen.terminal()
    next_key, typed = _question_keys(), []

    def write(text: str) -> None:
        out.write(text)
        out.flush()

    def flip() -> None:
        write("\r\033[K")
        fold.toggle()
        write(prompt + "".join(typed))

    with _unechoed():
        mouse = fold.mouse
        write((_MOUSE_ON if mouse else "") + prompt)
        try:
            while True:
                key = next_key()
                if key == "\x1b":
                    sequence = _sequence(next_key)
                    click = _CLICK.fullmatch(sequence)
                    if click is None:
                        key = sequence if len(sequence) == 1 else ""
                    elif int(click[1]) >= 64:
                        # The wheel: the terminal scrolls by itself only while the
                        # mouse is its own, so it has it until a key is pressed.
                        write(_MOUSE_OFF)
                        mouse = False
                        continue
                    else:
                        if click[1] == "0" and click[3] == "m" and fold.holds(int(click[2])):
                            flip()
                        continue
                elif key in ("", "\x04"):
                    raise EOFError
                if os.name == "nt" and key in ("\x00", "\xe0"):
                    next_key()                  # an arrow or a function key: two codes
                    continue
                if fold.mouse and not mouse:
                    write(_MOUSE_ON)
                    mouse = True
                if key == "\x0f":
                    flip()
                elif key in ("\r", "\n"):
                    write("\n")
                    return "".join(typed)
                elif key == "\x03":
                    raise KeyboardInterrupt
                elif key in ("\x7f", "\x08"):
                    if typed:
                        typed.pop()
                        write(f"\r\033[K{prompt}{''.join(typed)}")
                elif key >= " ":
                    typed.append(key)
                    write(key)
        finally:
            if fold.mouse:
                write(_MOUSE_OFF)


def _ask_approval(action_label: str, details: list[tuple[str, str]], rule: str = "",
                  hunks: bool = False) -> bool | str:
    from aetheris import permissions

    print()
    print(f"  {S.WARN}⚠  {S.BOLD}Approval Required{S.R}")

    from aetheris import vault

    filled, shown, boxed = [], [], []
    for label, value in details:
        drawn = isinstance(value, DrawnAbove)
        # The one place every tool's arguments are shown, so it sees whatever a
        # model sent - a dict where a path was wanted, a number, None. The gate
        # in front of `run_cmd` and `delete_file` must not be what raises.
        label, value = str(label), value if isinstance(value, str) else str(value)
        # By this point a `{{env:NAME}}` has already been expanded for the
        # handler, so the box would otherwise print the key itself - into a
        # terminal, a scrollback and quite possibly a screenshot. It goes back
        # to reading as the placeholder, and a line below says it is filled in.
        hidden = vault.redact(value)
        if hidden != value:
            filled += [n for n in vault.used_in({"v": hidden}) if n not in filled]
            value = hidden
        # A model's text acted on by the terminal (`\r`, cursor-up, erase-line)
        # can show a command other than the one being approved.
        shown.append((config.visible(label), config.visible(value)))   # a remote approver's too
        if not drawn:
            boxed.append(shown[-1])
    fold = _Fold(boxed)
    if filled:
        # Said outright rather than left to be inferred from the placeholder:
        # approving this hands a real secret to whatever is about to run.
        print(f"  {S.MUTED}◆ {', '.join(filled)} "
              f"{'is' if len(filled) == 1 else 'are'} filled in from .env when "
              f"this runs - the model has not seen {'it' if len(filled) == 1 else 'them'}{S.R}")

    if rule:
        # A rule as long as the command it allows only says the box again.
        named = (config.visible(rule) if len(rule) <= 60 and "\n" not in rule
                 else f"{config.visible(rule.split('(', 1)[0])}(…) for exactly what is above")
        print(f"  {S.GRAY}a = always allow {S.WHITE}{named}{S.GRAY} (saved to .permissions.json){S.R}")
        choices = f"{S.MUTED}[{S.OK}y{S.MUTED}/{S.ERR}n{S.MUTED}/{S.INFO}a{S.MUTED}]{S.R}"
    else:
        choices = f"{S.MUTED}[{S.OK}y{S.MUTED}/{S.ERR}n{S.MUTED}]{S.R}"
    if hunks:
        print(f"  {S.GRAY}h = choose which hunks to keep{S.R}")
        choices = choices.replace(f"{S.MUTED}]", f"{S.MUTED}/{S.INFO}h{S.MUTED}]")

    offered = [("y", "Allow"), ("n", "Deny")]
    if rule:
        offered.append(("a", f"Always allow {rule}"))
    if hunks:
        offered.append(("h", "Choose hunks"))
    try:
        answer = ask_the_driver(f"{action_label} - approval required", shown, offered,
                                f"  {S.WARN}Allow? {choices} {S.WARN}›{S.R} ",
                                **({"fold": fold} if fold.long and not fold.open else {}))
    except KeyboardInterrupt:          # as it always has been: interrupted is denied
        print()
        return False
    if answer is None:
        return False
    answer = answer.strip().lower()

    if answer == "a" and rule:
        saved, where = permissions.add_rule(permissions.exactly(rule), "allow")
        if saved:
            print(f"  {S.OK}✓ Always allowing {rule}{S.R} {S.MUTED}({where}){S.R}")
        else:
            print(f"  {S.ERR}✗ Could not save the rule: {where}{S.R}")
        return True
    if answer == "h" and hunks:
        return "hunks"
    return answer == "y"


def _fmt_tokens(prompt_t: int, comp_t: int, total_dur: float, eval_dur: float,
                turn: dict | None = None):
    """The cost of the request that just finished, and of the turn it ended.

    The first line is one request: its TPS and its duration only mean anything
    per request. The second is what the person actually spent on the thing they
    asked for - the request above plus every follow-up the tool loop made to
    get there - and it appears only when those are different numbers, so an
    ordinary answer looks exactly as it always did.
    """
    total = prompt_t + comp_t
    tps = (comp_t / eval_dur) if eval_dur > 0 else 0.0
    print(
        f"\n  {S.MUTED}─ tokens: "
        f"{S.GRAY}{prompt_t}{S.MUTED} in · "
        f"{S.GRAY}{comp_t}{S.MUTED} out · "
        f"{S.GRAY}{total}{S.MUTED} total · "
        f"{S.GRAY}{total_dur:.1f}s{S.MUTED} · "
        f"{S.GRAY}TPS: {tps:.1f}{S.R}"
    )
    if turn and turn.get("requests", 0) > 1:
        cached = turn.get("cached", 0) or 0
        share = (f" · {S.GRAY}{cached:,}{S.MUTED} of it cached"
                 if cached else "")
        print(f"  {S.MUTED}─ this turn: "
              f"{S.GRAY}{turn['requests']}{S.MUTED} requests · "
              f"{S.GRAY}{turn['prompt'] + turn['completion']:,}{S.MUTED} tokens{share}{S.R}")
    print()


def _report_cache(prompt_tokens: int, cached: int, requests: int) -> None:
    """Whether the provider's prompt cache is actually being read.

    Caching is a prefix match, and a byte that moves invalidates everything
    after it - silently, as a bill rather than an error. So the number is
    printed rather than the intention: a hit rate near zero after several
    requests means something upstream is rewriting the prefix, and saying
    "caching is on" would be reporting success nobody verified (5.10).

    Ollama is the quiet case and the right one: it reuses the prefix in its own
    KV cache, charges nothing for it, and reports nothing about it. Nothing is
    claimed on its behalf.
    """
    from aetheris import providers
    try:
        provider = providers.current()
    except Exception:
        return
    if not provider.needs_key:          # a local model; nothing is billed
        return
    if cached:
        share = int(cached / max(1, prompt_tokens) * 100)
        print(f"  {S.OK}cache{S.R} {S.WHITE}{cached:,}{S.R} "
              f"{S.MUTED}prompt tokens read from {provider.label}'s cache "
              f"- {share}% of all input, billed at a fraction{S.R}")
    elif requests > 2:
        print(f"  {S.WARN}cache{S.R} {S.MUTED}nothing read from {provider.label}'s "
              f"cache in {requests} requests. Either the prompt is under that "
              f"model's minimum, or something is rewriting the prefix{S.R}")


def _fixed_overhead(messages: list[dict]) -> int:
    """What every request pays before the conversation is even counted.

    Almost all of it is the tool list, and *where* the tool list travels is not
    the point: over the text protocol it is in the system prompt, over a native
    interface it is in the request's own `tools` field instead - and it is
    tokenised either way. Measured against gemma4:e4b the two come to 6,013 and
    5,958 tokens. Counting only `messages[0]` would report 1,866 for the native
    one and quietly hide two thirds of the bill.
    """
    if not messages:
        return 0
    total = _estimate_tokens(messages[:1])
    try:
        from aetheris import llm_client
        if llm_client.native_enabled():
            import json as _json
            total += _estimate_tokens([{"role": "user", "content": _json.dumps(
                llm_client.native_tools(), ensure_ascii=False)}])
    except Exception:
        pass            # a display must not fail because a provider is down
    return total


def display_usage_graph(messages: list[dict]):
    if not config.token_history:
        print(f"  {S.GRAY}No token usage data yet.{S.R}")
    else:
        # One bar per turn, not per request to the model. Answering one thing
        # the person asked takes another request after every tool result, and
        # counting those separately drew a conversation five bars long that the
        # person had spoken in once.
        turns = token_turns()
        totals = [t["prompt"] + t["completion"] for t in turns]
        max_val = max(totals) if totals else 0

        print(f"\n  {S.BOLD}{S.ACCENT}Token Usage History{S.R}")
        print(f"  {_hr(width=max(len(totals) * 4 + 10, 30))}")

        rows = 8
        if max_val == 0:
            print(f"  {S.GRAY}No tokens used yet.{S.R}")
        else:
            bar_chars = ["░", "▒", "▓", "█"]
            for row in range(rows, 0, -1):
                threshold = (max_val / rows) * row
                label = f"{int(threshold):>7}"
                line = f"  {S.MUTED}{label} │{S.R} "
                for val in totals:
                    ratio = val / max_val if max_val else 0
                    bar_level = int(ratio * rows)
                    if bar_level >= row:
                        intensity = min(3, int((val / max_val) * 4))
                        line += f"{S.ACCENT}{bar_chars[intensity]}{bar_chars[intensity]} {S.R}"
                    else:
                        line += "   "
                print(line)

            x_border = "  " + " " * 8 + f"{S.MUTED}╰" + "─" * (len(totals) * 3) + f"{S.R}"
            print(x_border)
            x_labels = "  " + " " * 9
            for i in range(1, len(totals) + 1):
                x_labels += f"{S.GRAY}{i:02d}{S.R} "
            print(x_labels)

        total_prompt = sum(t["prompt"] for t in turns)
        total_comp = sum(t["completion"] for t in turns)
        total_all = total_prompt + total_comp
        requests = sum(t["requests"] for t in turns)
        total_cached = sum(t.get("cached", 0) or 0 for t in turns)

        print(f"\n  {S.BOLD}Cumulative Token Usage{S.R}")
        print(f"  {S.GRAY}prompt{S.R} {S.WHITE}{total_prompt:,}{S.R}  "
              f"{S.GRAY}completion{S.R} {S.WHITE}{total_comp:,}{S.R}  "
              f"{S.GRAY}total{S.R} {S.BOLD}{S.WHITE}{total_all:,}{S.R}")
        # The count the bars no longer show. A turn that took nine requests is
        # a turn worth looking at, and it is the tool calls that make it nine.
        print(f"  {S.GRAY}turns{S.R} {S.WHITE}{len(turns)}{S.R}  "
              f"{S.GRAY}model requests{S.R} {S.WHITE}{requests:,}{S.R}  "
              f"{S.GRAY}per turn{S.R} {S.WHITE}{requests / max(1, len(turns)):.1f}{S.R}")
        busiest = max(turns, key=lambda t: t["requests"])
        if busiest["requests"] > 1:
            print(f"  {S.MUTED}busiest turn: {busiest['requests']} requests, "
                  f"{busiest['prompt'] + busiest['completion']:,} tokens{S.R}")
        _report_cache(total_prompt, total_cached, requests)

    est_tokens = _estimate_tokens(messages)
    budget = _get_ctx_budget()
    usage_pct = min(100, int(est_tokens / max(1, budget) * 100))
    usage_color = S.OK if usage_pct < 60 else (S.WARN if usage_pct < 85 else S.ERR)
    pairs = _get_conv_pairs(messages)
    overhead = _fixed_overhead(messages)

    print(f"\n  {S.BOLD}Session Context Usage{S.R}")
    # NOT "turns". `_get_conv_pairs` starts a new block at every user message
    # that is not a tool result, and the harness writes several of those
    # itself: each of deepthink's six stage instructions, the nudge after an
    # empty reply, the one after an unparseable call, a channel note, a `!`
    # command. So one question can be seven blocks, and calling both numbers
    # "turns" on one screen said the conversation was seven times what it was.
    print(f"  {S.GRAY}blocks{S.R} {S.WHITE}{len(pairs)}{S.R} "
          f"{S.MUTED}(what compression keeps or drops){S.R}")
    print(f"  {S.GRAY}ctx{S.R}    {S.WHITE}{len(messages)} messages{S.R}")
    print(f"  {S.GRAY}tokens{S.R} {usage_color}~{est_tokens:,}{S.R} {S.MUTED}/ {budget:,} ({usage_pct}%){S.R}")
    if overhead:
        # Of the whole request, not of `messages`: over a native interface the
        # tool schemas are counted in `overhead` but travel beside the message
        # list, so dividing by the message list alone can exceed 100%.
        beside = overhead - (_estimate_tokens(messages[:1]) if messages else 0)
        share = min(100, int(overhead / max(1, est_tokens + beside) * 100))
        print(f"  {S.GRAY}fixed{S.R}  {S.WHITE}~{overhead:,}{S.R} "
              f"{S.MUTED}of that is the system prompt and tool list - "
              f"{share}% of each request, and re-sent with every one{S.R}")
    print()
