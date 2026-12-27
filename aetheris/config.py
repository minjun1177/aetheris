# Only what this file itself uses. Everything else moved out with the code that
# needed it, and leaving the imports behind was not free: `bs4`, `requests`,
# `psutil` and `duckduckgo_search` were imported here unguarded, so any one of
# them missing stopped the whole program from starting - `config` is the base of
# the import graph (ARCHITECTURE 5.2). A machine with no `bs4` could not open a
# chat window, let alone search.
import contextvars
import functools
import json
import math
import os
import platform
import re
import shutil
import sys
import types
import unicodedata

from aetheris import atomic
from aetheris import paths

# `Parser`, `Query` and `QueryCursor` look unused here and are not: `tools.py`
# reaches them as `config.Parser` and friends, so that the optional-dependency
# guard lives in exactly one place. Do not delete them.
try:
    from tree_sitter import Language, Parser, Query, QueryCursor
    import tree_sitter_python as _ts_python
    import tree_sitter_javascript as _ts_javascript
    import tree_sitter_typescript as _ts_typescript
    import tree_sitter_java as _ts_java
    import tree_sitter_c as _ts_c
    import tree_sitter_cpp as _ts_cpp
    import tree_sitter_go as _ts_go
    import tree_sitter_rust as _ts_rust
    import tree_sitter_c_sharp as _ts_csharp
    TREE_SITTER_AVAILABLE = True

    _TS_LANGUAGES = {
        "python":     Language(_ts_python.language()),
        "javascript": Language(_ts_javascript.language()),
        "typescript":  Language(_ts_typescript.language_typescript()),
        "tsx":         Language(_ts_typescript.language_tsx()),
        "java":       Language(_ts_java.language()),
        "c":          Language(_ts_c.language()),
        "cpp":        Language(_ts_cpp.language()),
        "go":         Language(_ts_go.language()),
        "rust":       Language(_ts_rust.language()),
        "csharp":     Language(_ts_csharp.language()),
    }

    _EXT_TO_LANG = {
        ".py": "python", ".pyw": "python",
        ".js": "javascript", ".mjs": "javascript", ".cjs": "javascript",
        ".ts": "typescript", ".tsx": "tsx",
        ".java": "java",
        ".c": "c", ".h": "c",
        ".cpp": "cpp", ".cc": "cpp", ".cxx": "cpp", ".hpp": "cpp", ".hxx": "cpp",
        ".go": "go",
        ".rs": "rust",
        ".cs": "csharp",
    }
except ImportError:
    TREE_SITTER_AVAILABLE = False
    _TS_LANGUAGES = {}
    _EXT_TO_LANG = {}

# Re-exported the same way: `app.py` reads `config.PromptSession`,
# `config.FileHistory` and `config.ANSI` behind `PROMPT_TOOLKIT_AVAILABLE`.
try:
    from prompt_toolkit import PromptSession
    from prompt_toolkit.history import FileHistory
    from prompt_toolkit.completion import Completer, Completion
    from prompt_toolkit.formatted_text import ANSI
    from prompt_toolkit.styles import Style
    # What lets another agent's message be printed *above* a prompt that is
    # already waiting for a line, instead of on top of what is being typed.
    from prompt_toolkit.patch_stdout import patch_stdout
    # ...and what lets the prompt be told where to draw, so its own
    # rendering can be kept out of what the remote mirrors.
    from prompt_toolkit.output.defaults import create_output
    PROMPT_TOOLKIT_AVAILABLE = True

    from prompt_toolkit.completion import merge_completers

    class SlashCommandCompleter(Completer):
        """The commands, with what each one does shown beside it.

        It used to offer bare names and nothing else: a menu of forty words
        with no hint of what any of them did, and it stopped the moment a space
        was typed - so `/mcp ` and `/set ` , where the thing you cannot
        remember is exactly what comes next, offered nothing at all.

        What to suggest is not decided here. `suggest(text)` is handed the line
        so far and answers with (what to insert, what to show, what it does),
        which keeps the command table in `tui` where `/help` reads it too.
        """

        def __init__(self, suggest):
            self.suggest = suggest

        def get_completions(self, document, complete_event):
            text = document.text_before_cursor
            if not text.startswith("/") or "\n" in text:
                return
            try:
                rows = self.suggest(text)
            except Exception:
                return          # a menu is a convenience; it never stops typing
            for insert, shown, meta in rows:
                yield Completion(insert, start_position=-len(text),
                                 display=shown, display_meta=meta)

    # `@` at the start of a word opens this, and it lists what is actually in
    # the directory being typed - so the path is picked from disk rather than
    # remembered and mistyped. Arrow keys move through the menu and Tab inserts;
    # both come from prompt_toolkit once the completions are yielded.
    _AT_WORD = re.compile(r'(?:^|(?<=\s))@("[^"]*|\'[^\']*|[^\s]*)$')

    class PathMentionCompleter(Completer):
        """Files and directories for the `@` mention under the cursor.

        A directory completes with its separator still attached and no space
        after it, which is what makes typing straight on through `@src/` work:
        the next keystroke re-opens this against the directory just entered.
        That separator is `/` on every platform, so the completion reads back
        the way the path was typed.
        """

        def get_completions(self, document, complete_event):
            match = _AT_WORD.search(document.text_before_cursor)
            if not match:
                return
            typed = match.group(1).lstrip("\"'")
            directory, prefix = os.path.split(typed)
            base = os.path.expanduser(directory) if directory else "."
            try:
                names = sorted(os.listdir(base), key=str.lower)
            except OSError:
                return                      # half-typed directory: nothing to offer

            for name in names:
                # Dotfiles stay out of the way until the dot is typed, which is
                # the difference between a useful menu and 40 lines of .git.
                if name.startswith(".") and not prefix.startswith("."):
                    continue
                if not name.lower().startswith(prefix.lower()):
                    continue
                is_dir = os.path.isdir(os.path.join(base, name))
                # Joined with a forward slash rather than os.sep: the text here
                # replaces what the user typed, and they typed `src/`. Windows
                # opens either separator, so the one that matches the line wins.
                full = f"{directory}/{name}" if directory else name
                if is_dir:
                    full += "/"
                yield Completion(
                    full,
                    start_position=-len(typed),
                    display=name + ("/" if is_dir else ""),
                    display_meta="dir" if is_dir else _entry_size(os.path.join(base, name)),
                )

    # `!` at the front means the line is a command for this machine rather than
    # a message for the model - two very different things typed into one box.
    # It used to look identical to a message until Enter, and the first sign
    # that a line had run as a shell command was the shell command running.
    from prompt_toolkit.application import get_app
    from prompt_toolkit.lexers import Lexer

    SHELL_PREFIX = "!"

    def typing_shell() -> bool:
        """Whether the line being typed now is a `!` command."""
        try:
            return get_app().current_buffer.text.lstrip().startswith(SHELL_PREFIX)
        except Exception:
            return False        # no application running: it is not being typed

    from prompt_toolkit.filters import Condition

    def _wants_the_menu() -> bool:
        """Whether the line being typed is one the completion menu speaks to.

        `complete_while_typing` is what makes `/` and `@` open their menus
        without anybody pressing Tab, and it is also what makes prompt_toolkit
        keep `reserve_space_for_menu` rows free *under the prompt at all times*
        - eight blank lines below the cursor, whether or not a menu is coming,
        for the whole time you are sitting there typing an ordinary sentence.
        (`app._prompt_session` opens its menu above the line and reserves none.)

        The reservation is read on every render, so it can be earned rather
        than held: this says yes only for a line that starts with `/` or has an
        `@` word in it, which is exactly when a menu is about to appear. Tab
        still completes anything, any time - that is a different path.
        """
        try:
            text = get_app().current_buffer.document.text_before_cursor
        except Exception:
            return False
        return text.lstrip().startswith("/") or bool(_AT_WORD.search(text))

    COMPLETE_WHILE_TYPING = Condition(_wants_the_menu)

    class ShellLineLexer(Lexer):
        """Colour the whole line while it is a shell command.

        A lexer rather than anything cleverer because prompt_toolkit already
        re-runs it on every keystroke, so the colour appears the moment the
        `!` is typed and goes the moment it is deleted.
        """

        def __init__(self, style: str):
            self.style = style

        def lex_document(self, document):
            shell = document.text.lstrip().startswith(SHELL_PREFIX)
            style = self.style if shell else ""

            def get_line(number):
                return [(style, document.lines[number])]

            return get_line

    def _entry_size(path) -> str:
        try:
            size = os.path.getsize(path)
        except OSError:
            return ""
        for unit in ("B", "KB", "MB", "GB"):
            if size < 1024 or unit == "GB":
                return f"{size:.0f}{unit}" if unit == "B" else f"{size:.1f}{unit}"
            size /= 1024
        return ""
except ImportError:
    PROMPT_TOOLKIT_AVAILABLE = False
    SHELL_PREFIX = "!"          # the plain prompt runs `!` lines too


MODEL = "gemma4:e4b"

# Where the local Ollama daemon is. It was `localhost:11434` with no way to say
# otherwise: an Ollama on another machine, on another port, or behind a tunnel
# could only be reached by editing this file. `/set OLLAMA_HOST http://box:11434`
# is what that should have been all along.
#
# `$OLLAMA_HOST` still wins while this is at its default, because that is the
# variable the Ollama tools themselves read and it would be rude to ignore it;
# changing this setting is an explicit instruction and wins over both.
#
# By number, as Ollama itself has it: Windows tries `localhost` as ::1 first,
# where Ollama does not listen, and takes two seconds to give up on it.
OLLAMA_HOST = "http://127.0.0.1:11434"

CURRENT_OS = platform.system()

FILE_MAX_DISPLAY_LENGTH = 1000

# Under ~/.aetheris, not the working directory - see paths.py for why. Both
# stay plain settings, so a caller that wants them somewhere else still can.
MEMORY_FILE = paths.state("memory.json")
SESSION_DIR = paths.state("sessions")
HISTORY_FILE = paths.state("history")

# A memory written with `important` is put into the system prompt at the start
# of every session rather than waiting to be looked up (`session
# .memory_prompt_section`). The prompt is paid for on every turn, so both the
# number of them and the length of each are capped: a model that marks forty
# things important should not spend a tenth of the context window saying so.
MEMORY_IMPORTANT_MAX = 20
MEMORY_IMPORTANT_CHARS = 600

# Notes are the other half of remembering: markdown about one project rather
# than facts about the person, one file per note under `NOTES_DIR/<project>/`.
# Only the titles reach the prompt (`notes.notes_prompt_section`), so the cap
# here is on how many lines that list may run to - the bodies cost nothing
# until `read_note` asks for one.
# An image rides on a message as a path and is encoded on the way out
# (`images.py`). The long edge is what the hosted providers scale to anyway, so
# resizing here costs nothing and stops a phone photograph from being refused
# by the API instead of by the harness. The byte ceiling is the strictest of
# the four (Anthropic's 5MB), applied after any resize.
IMAGE_MAX_EDGE = 1568
IMAGE_MAX_BYTES = 5 * 1024 * 1024
# Images per message. A model that has been handed nine screenshots has not
# been helped, and each one is prompt paid for on every turn of the tool loop.
IMAGE_MAX_PER_MESSAGE = 4

NOTES_DIR = paths.state("notes")
NOTES_TITLES_MAX = 40
# A note comes back into the conversation whole, so the ceiling is the point at
# which one note stops being something a small model can take in at once.
NOTE_MAX_CHARS = 20000

# Sessions are filed under a human title instead of a timestamp. AUTO_TITLE lets
# the model name a new session after its first exchange; /title overrides it.
AUTO_TITLE = True
SESSION_TITLE = ""
# The Attacca session this conversation continues, when Attacca is the
# provider. Saved with the session file, so /load picks the same one up.
ATTACCA_SESSION = ""
# The last event of that session this terminal has drawn. What Attacca holds
# past it was said somewhere else - a message typed into the web app - and is
# what gets shown here the next time the prompt is open.
ATTACCA_CURSOR = 0
# The plan-mode job that session belongs to, when `/planmode` started it as one.
# While it is set, what is typed goes on to that job's session rather than
# starting another.
ATTACCA_JOB = ""
SESSION_TITLE_MAX_LEN = 60
SESSION_SLUG_MAX_LEN = 48

# The two markers a tool result may begin with, and the only two the harness
# reads back out of one. `[Error]` means the tool ran and failed; `[System]`
# means it was refused before it ran - a deny rule, a read-only stage, an
# approval the user declined. Anything else is a result.
#
# They are anchors, never searched for: a page fetched by `get_url`, a file read
# by `read_file` or the output of a `grep` may contain either string as ordinary
# content, and treating that as a failure marks good output bad. They live here
# because three modules need them and none can import the others - `tools`
# writes them, `llm_client` counts them, `tui` colours them.
TOOL_ERROR_PREFIX = "[Error]"
TOOL_REFUSAL_PREFIX = "[System]"

# A single `@path` can name a file of any size, and the context window is the
# scarce thing. Cut at this many characters with a line saying so, rather than
# letting one mention crowd out the conversation it was meant to inform.
MENTION_MAX_CHARS = 40000

SEARCH_MAX_RESULTS = 5
SEARCH_QUERY_MAX_CHARS = 200    # a query leaves the machine unasked; data does not ride in one
# get_url runs without asking. It never goes to this machine or its network
# (netguard.py) unless this is on, and a URL longer than this is asked about,
# since a long URL is how data leaves inside one.
URL_ALLOW_PRIVATE = False
GET_URL_QUIET_CHARS = 300
# "jina": `get_url` reads pages as markdown through r.jina.ai (every URL it
# fetches is then sent there; JINA_API_KEY in the environment raises its limits),
# falling back to fetching directly. "direct": never.
GET_URL_READER = "direct"

# Point this at a self-hosted SearXNG (e.g. "http://localhost:8080") to make
# candidate generation fully local. Empty = use the keyless public sources only.
SEARXNG_URL = ""

SEARCH_CANDIDATES = 10          # results requested per source
SEARCH_FETCH_PAGES = 8          # pages actually downloaded and read
SEARCH_PAGE_CHARS = 60000       # per-page text kept for ranking
SEARCH_PASSAGE_CHARS = 900      # passage size, and the snippet size returned
SEARCH_RESULT_CHARS = 6000      # ceiling on the whole tool result
SEARCH_SOURCE_TIMEOUT = 12
SEARCH_FETCH_TIMEOUT = 10
SEARCH_TOTAL_TIMEOUT = 25

NUM_CTX = 32768*2
NUM_PREDICT = 6144          # 2048 and 4096 both truncated file writes mid-way.
                            # Keep this an int: every hosted API rejects a float
                            # in max_tokens, and 4096*1.5 is a float.

# Look once a day, in the background, for a newer Aetheris on PyPI, and say so
# once between turns. Nothing is installed without /update and a yes.
UPDATE_CHECK = True

# Ring the terminal bell when a turn that took at least this many seconds ends,
# so a long one can be left to run in another window. 0 turns it off.
TURN_BELL_SECONDS = 30

# A request refused with 429 or a 5xx, or a connection that dropped before any
# answer, is tried again this many times - after 1, 2 and 4 seconds, or as long
# as the server's Retry-After asks, up to a minute. Never once a reply has
# started arriving. 0 turns it off.
PROVIDER_RETRIES = 3

# How long Ollama keeps the model loaded after a request. Its own default is
# five minutes, and a test run or a long read of the output is longer than
# that: the next turn then waits tens of seconds for the model to load again.
# A duration ("30m", "2h"), seconds, or "-1" for ever. Empty sends nothing and
# leaves it to the server.
OLLAMA_KEEP_ALIVE = "30m"
# Unset (None) sends nothing and the model's own Modelfile decides. A low
# temperature suits tool calls; a fixed seed makes a benchmark repeatable.
OLLAMA_TEMPERATURE = None
OLLAMA_SEED = None

AUTO_ALLOW = False
# The step short of it: writing, editing, copying and moving files inside the
# project runs without asking; commands, deletes and anything outside the
# project still ask. One of the modes Shift+Tab moves through (`modes`).
ACCEPT_EDITS = False
# Whether a drag with the mouse, while the prompt is open, selects what it
# crosses the way this program understands it - a thought without its gutter,
# an answer without what is under it - and copies it. The terminal cannot do
# both: with this on, the mouse belongs to the program for as long as the
# prompt is open, and the terminal's own selection takes Shift. The wheel
# still scrolls, by handing the mouse back until a key is pressed
# (`promptkeys.hand_back`). Off leaves the mouse to the terminal altogether.
MOUSE_SELECT = True
# Vi keys in the prompt: Esc for normal mode, `i` back to insert. Off is the
# emacs-style editing prompt_toolkit gives by default.
VIM_MODE = False
# A command whose first line is drawn over the mode line; it gets the session
# as JSON on stdin (`statusline`). Empty: Claude Code's `statusLine` from
# ~/.claude/settings.json when CLAUDE_COMPAT is on, else no line.
STATUS_LINE_COMMAND = ""
# Read Claude Code's own settings where Aetheris has an equivalent.
CLAUDE_COMPAT = True
# Read CLAUDE.md, .claude/CLAUDE.md and CLAUDE.local.md as instructions files.
# Off, a project's Claude Code notes stay Claude Code's alone.
READ_CLAUDE_MD = True
RETURN_ALL_FILE_CONTENT = True
# Whether a `!command` and what it printed are given to the model. On, both
# join the conversation, so the next question can be about them; off, the
# command is the person's alone - run, shown, and kept nowhere a model reads.
RETURN_SHELL_OUTPUT = True
SAVE_CHAT_HISTORY = True
CUSTOM_PERSONA = ""

# run_cmd stays connected to the command instead of waiting for it to finish.
# When the output goes quiet for CMD_IDLE_TIMEOUT the process is most likely
# sitting at a prompt, so what it printed is handed to the model, which answers
# with send_input. It never gets the user's terminal: its prompts are captured,
# so holding the terminal only froze the app with nothing on screen.
CMD_IDLE_TIMEOUT = 0.6      # silence this long is worth looking at
CMD_WAIT_TIMEOUT = 8        # ...but silence only counts as a prompt after this,
                            # unless the output looks like one or /proc confirms it
CMD_IDLE_GRACE = 2.5        # Windows/macOS, where /proc cannot be asked: how long
                            # silence with no CPU burned has to last instead
CMD_TIMEOUT = 120           # ceiling on any single read from a command
CMD_OUTPUT_CHARS = 6000     # per-read output ceiling; the newest is kept
CMD_MAX_SESSIONS = 3        # live commands kept at once; the oldest is dropped
CMD_SESSION_LIFETIME = 900  # seconds a live command may sit idle before it is killed

# `run_cmd` with `background` set: the command runs on while the conversation
# goes on, and the model is told when it ends - in the middle of a turn before
# its next request, and at an idle prompt by a turn of its own (see
# background.py). A dev server, a long build, a test suite that takes minutes.
BACKGROUND_MAX_JOBS = 4         # running at once; a fifth is refused, not queued
BACKGROUND_OUTPUT_CHARS = 200000  # of one job's output, the newest kept in memory
BACKGROUND_WAKE = True          # a job that ends while the prompt is empty starts a turn
# A run_cmd, MCP or web call still running after this many seconds becomes a
# background job, and the turn goes on; Ctrl+B does it at once. 0: only the key.
AUTO_BACKGROUND_SECONDS = 30

# run_python: one Python process kept alive beside the harness, so the model can
# work something out - a calculation, a regex, what a function really returns -
# instead of guessing at it, and keep what it defined for the next call. See
# vm.py. It is isolation from mistakes, not from a hostile program: the code
# runs as you, and that is why it still asks before running.
VM_TIMEOUT = 20             # wall clock per call; over it the VM is killed and
                            # restarted, and the model is told its variables are gone
VM_OUTPUT_CHARS = 4000      # ceiling on printed output; the middle is dropped
VM_MEMORY_MB = 512          # address space the code may take (POSIX only; 0 = no limit)
VM_FILE_MB = 64             # largest file the code may write (POSIX only; 0 = no limit)

MAX_TOOL_CALLS = 10

# Sub-agents (spawn_agent). A sub-agent gets a hard turn budget instead of the
# assistant's "shall I keep going?" prompt - the point of delegating is not
# being asked about it. Depth 1 means sub-agents cannot hire sub-agents, which
# is the only setting with a bounded cost.
# Hosted providers get the tool list through their own function-calling
# interface instead of the <tool_call> text protocol. It is more accurate, and
# it is about 12KB less *prompt text* - but not less prompt, which is what
# costs: measured against gemma4:e4b the two come to 6,013 and 5,958 tokens, a
# difference of 55. The schemas move out of the system prompt and into the
# request's own `tools` field, and they are tokenised either way. Choose this
# for accuracy, not to save context. Set False to force text everywhere, e.g.
# against an OpenAI-compatible server that has no tool support.
NATIVE_TOOLS = True

# Commit each file an AI tool changes, on its own, so /undo can take it back.
# Only the paths the tool named are committed - whatever else you have staged
# or changed is left alone. Toggle it in a session with /autocommit.
GIT_AUTO_COMMIT = True

# Auto-verify: after a turn changes a file, run the project's own check and put
# a failure in front of the model instead of hoping it thinks to check itself.
# Only a check the project already declares is ever run - see verify.py, which
# also explains why a slow one turns itself off. Toggle it with /autoverify.
AUTO_VERIFY = True
VERIFY_TIMEOUT = 90         # seconds one check gets before it is killed and disabled
VERIFY_OUTPUT_CHARS = 2000  # of a failure, the tail - which is where it is written down

# Lint the one file a tool just wrote (ruff, else pyright, else a syntax check)
# and hand the problems back with the tool's result. See diagnostics.py.
LINT_ON_EDIT = True
LINT_TIMEOUT = 15           # seconds one linter run gets
LINT_OUTPUT_CHARS = 1500    # of the diagnostics, what the model is shown
# A plugin's language server (lsp.py) checks the files it handles instead of
# the linter: how long a write waits for the server's diagnostics.
LSP_DIAGNOSTICS_WAIT = 3.0  # seconds

# Run what the model starts (`run_cmd`, `run_python`, auto-verify) in an OS
# sandbox: readable everywhere, writable only in the project, `/add-dir` dirs
# and a scratch dir that stands in for /tmp. bubblewrap on Linux, sandbox-exec
# on macOS, a low-integrity token on Windows. With the tool missing the command
# is refused, never run bare. See sandbox.py and docs/running-commands.md.
SANDBOX = False
# Let a sandboxed command reach the network. Off blocks it on Linux and macOS;
# Windows cannot block it either way.
SANDBOX_NETWORK = False

# Hooks: the person's own commands, run before a tool call, after one, and when
# a turn ends - from ~/.aetheris/hooks.json and a trusted .hooks.json. See hooks.py.
HOOKS_ENABLED = True
HOOK_TIMEOUT = 30           # seconds one hook gets before it counts as failed
HOOK_OUTPUT_CHARS = 2000    # of what a hook printed, what is kept

# /tdd locks this project's test files for one request, so "make this test
# pass" cannot be answered by editing the test. It lifts itself when the turn
# ends. The whole point is to stay in the loop longer than usual, so it gets a
# larger budget than the ordinary one in llm_client.
TDD_LOCK = False            # armed by /tdd for one turn; not a user setting
TDD_VERIFY_FAILURES = 6

# Directories `/add-dir` has made part of the project for this session: a read
# there is not asked about, and accept-edits mode edits there without asking,
# exactly as in the working directory. Absolute and resolved; not a setting.
ADDED_DIRS: list = []

SUBAGENT_MAX_TURNS = 12
SUBAGENT_MAX_DEPTH = 1
# The models `spawn_agent` may be pointed at, named in the system prompt so the
# assistant can choose one for the job: "provider:model" reaches another
# provider ("ollama:qwen3:4b", "anthropic:claude-haiku-5-5"), a bare name is a
# model of the current one. Empty says nothing, and any model may still be named.
SUBAGENT_MODELS: list = []

PLANMODE = False

# Deepthink: one request becomes plan -> check -> build -> review -> revise ->
# verify, driven by the harness rather than left to the model to remember. Off
# by default - it costs six turns where one would often do. Toggle with
# /deepthink. See deepthink.py.
DEEPTHINK = False
DEEPTHINK_READONLY = False      # set per stage by deepthink.py; not a user setting
# A pass whose final check says the work is still not done starts the chain
# again from the plan. This is the ceiling on that: a model that is never
# satisfied would otherwise never stop, and three passes is already 18 turns.
DEEPTHINK_MAX_PASSES = 3

LOADED_SKILLS = []
# The model's checklist for this conversation, written by `update_todos` and
# kept in the session file. See todos.py. Live state, not a setting.
TODOS = []

# --- secrets -----------------------------------------------------------------
# A `.env` is the one file whose contents are the secret, and a value the model
# reads does not stay read: it goes to the provider and into the session file
# on disk. So the harness reads it, hands the model `{{env:NAME}}`, and puts
# the real value back when the model uses that placeholder in something that
# runs. See vault.py, which also says plainly what this does not cover.
SECRET_REDACT = True
SECRET_MIN_LENGTH = 8       # below this a "secret" is a word like `dev`, and
                            # hiding it would rewrite every tool result
SECRET_FILES = []           # extra filenames to treat the same way
# A command that would have a `.env` secret filled in can print it in a form
# nothing hides (reversed, hashed, sent elsewhere), so whether it runs is
# decided apart from auto mode: a SECRET_RULES rule (permission-rule syntax,
# an exact `run_cmd(...)` or `call_api(https://api.stripe.com/*)`) runs it;
# otherwise SECRET_USE - ask (refused after SECRET_ASK_TIMEOUT seconds
# unanswered), blind (run it; the model gets the exit code - against an
# accident, not a model out to get the key), or deny. Refused ones wait in /secrets.
SECRET_RULES = []
SECRET_USE = "ask"
SECRET_ASK_TIMEOUT = 120

# --- the keyring -------------------------------------------------------------
# Where saved API keys are kept: the OS keyring where there is one (keystore.py),
# otherwise `providers.json` at 0600. Off keeps them in the file even where a
# keyring is available. The setting form of `AETHERIS_KEYRING=off`, which still
# switches it off when set: the environment is what a CI runner can reach.
KEYRING_ENABLED = True

# --- tool permissions --------------------------------------------------------
# Rules live in .permissions.json / ~/.aetheris/permissions.json. Empty rules
# behave exactly as before: the approval prompt decides.
PERMISSIONS_ENABLED = True

# --- the agent channel -------------------------------------------------------
# Several harnesses run in one project at once, and without this none of them
# knows the others exist - so two of them edit the same file and the second
# write throws the first away. The board lives in ~/.aetheris/channel/, one
# file per workspace. See channel.py; /agents shows it.
# A big MCP server is announced by name rather than described in full, and its
# tools' parameters arrive when the model calls `use_mcp_server`. One 24-tool
# server costs 3,549 tokens of prompt or 4,637 of native schema on *every*
# request; its name and its tools' names cost 130. Below MCP_LAZY_MIN_TOOLS the
# index would cost about what the schemas cost, so a small server is shown
# outright and no round trip is spent on it. False restores the old behaviour
# exactly. See mcp_client.
MCP_LAZY_TOOLS = True
MCP_LAZY_MIN_TOOLS = 6
LOADED_MCP_SERVERS = []     # what this conversation has asked for; not a setting

CHANNEL_ENABLED = True
CHANNEL_CLAIMS = True           # refuse an edit to a file another agent is holding
CHANNEL_CLAIM_TTL = 1800        # seconds a claim_files claim lasts
CHANNEL_WRITE_TTL = 300         # ...and one taken automatically by writing a file
CHANNEL_STALE = 120             # heartbeat age past which an agent is presumed gone
CHANNEL_POLL_SECONDS = 2        # how often an idle prompt looks for a new message

# A message addressed to an *idle* terminal starts a turn by itself: the channel
# presses Enter, because otherwise the answer waits for a person to come back to
# a keyboard and the agent that asked sits there for the afternoon. Only a
# direct message does it - a broadcast is news, and news needs no answer.
#
# `MAX` counts only the turns that came back with *nothing done* - see
# `channel.note_tool`. A turn that read a file, made a change or ran a test
# refills it, so two agents genuinely working can go back and forth all day;
# what runs out is the patience for an exchange that is only an exchange.
# **0 means no ceiling at all**, the same as `MAX_TOOL_CALLS`, and it is only a
# sane thing to set because of the counting above and because
# `CHANNEL_MAX_IDLE_REPLIES` refuses the loop from the other end too.
CHANNEL_AUTO_TURN = True
CHANNEL_AUTO_TURN_MAX = 3

# Messages one agent may send another with nothing done in between, before
# `send_agent_message` is refused. Two 4B models on one job spent the whole run
# asking each other to do it - "could you test it?" / "yes, could you test it?" -
# and recording that the other was handling it. Talking is one tool call and
# doing the job is twenty, so the loop is the cheap path and has to be closed
# rather than discouraged. 0 removes the limit.
CHANNEL_MAX_IDLE_REPLIES = 3

# The note every agent in a project shares as its plan. Not a field on the
# board: `notes.py` is already a per-project markdown store keyed by the same
# `channel.workspace()`, already shared by everybody here, and already
# announced in each of their system prompts. One answer to "what are we all
# doing", not two waiting to disagree. Empty turns the pointer off.
CHANNEL_PLAN_NOTE = "plan"

# --- remote control ----------------------------------------------------------
# `/remote on` opens one door into this session: a token-locked HTTP server on
# this machine, and anything that can open the URL it prints is at the prompt -
# it reads the transcript, types lines, and answers the approval prompts that
# would otherwise wait for somebody who has left the desk. Off by default, and
# loopback unless `/remote on lan` says otherwise, because it is a door into a
# shell. The token is made when the server starts and is deliberately not a
# setting: there is nothing here for `settings.json` to keep. See remote.py.
REMOTE_ENABLED = False
REMOTE_HOST = "127.0.0.1"       # `/remote on lan` binds every interface instead
REMOTE_PORT = 8765              # busy? the next 19 are tried before giving up
REMOTE_LINES = 500              # transcript lines kept for a phone to scroll
REMOTE_ASK_TIMEOUT = 300        # seconds a question waits before it counts as no
REMOTE_PAIR = "lan"             # when a browser must also type a code shown on
                                # this terminal before it can drive anything:
                                # "lan" (only when opened to the network),
                                # "always", or "never". The link crosses the
                                # network; the terminal does not, which is what
                                # makes the code a second factor rather than a
                                # second copy of the first.
REMOTE_MAX_BAD_TOKENS = 20      # wrong tokens from one address before it is shut out
REMOTE_LOCKOUT = 300            # ...and for how long. The first wrong one is reported
                                # at the prompt either way: on a network somebody
                                # else is on, that is the only warning there is.
# Changing the host or the port while a remote is open moves it there and prints
# the new link - a setting that takes effect only after something is turned off
# and on again is a setting that looks broken.

# --- reasoning ("thinking") models -------------------------------------------
# Reasoning models wrap their scratch work in <think> tags, or return it in
# Ollama's separate `thinking` field. It is never the answer, so by default it
# is neither shown nor kept in the conversation history.
SHOW_THINKING = False
STORE_THINKING = False

# --- MCP (Model Context Protocol) -------------------------------------------
# Servers are declared in ./.mcp.json (project) or ~/.aetheris/mcp.json (user).
MCP_ENABLED = True
MCP_STARTUP_TIMEOUT = 30        # seconds to wait for a server's initialize
MCP_CALL_TIMEOUT = 120          # seconds to wait for a tools/call result
MCP_BACKGROUND_TIMEOUT = 3600   # ... once that call has moved to the background
MCP_HTTP_TIMEOUT = 60           # per-request timeout for http/sse transports
MCP_RESULT_CHARS = 8000         # ceiling on a single MCP result handed to the model
MCP_MAX_TOOLS_PER_SERVER = 40   # keeps one chatty server from flooding the prompt
MCP_TRUSTED_SERVERS = []        # server names whose calls skip the approval prompt
MCP_DISABLED = []               # server names kept off; /mcp disable <name> adds one
MCP_AUTO_APPROVE_READONLY = False  # trust a tool's own readOnlyHint annotation

# One entry per request sent to the model, each carrying the turn it belongs to.
#
# A turn is one thing the person asked for, and answering it is very often
# several requests: the first one, then one more after every tool result, six
# of them under deepthink, and a sub-agent's whole conversation on top. `/usage`
# used to draw a bar per request, so a single question that took four tool calls
# read as five separate things the person had asked - and the graph said the
# conversation was five times as long as it was. `turn` is what groups them back
# together; `context.token_turns()` is the only place that does the grouping.
token_history = []

turn_index = 0


def next_turn() -> int:
    """Begin a turn. Everything sent to the model until the next call is in it."""
    global turn_index
    turn_index += 1
    return turn_index


def resume_turns() -> None:
    """Carry on past the turns a loaded session already recorded.

    Without this a resumed conversation restarts at 1 and its first request
    lands in the same group as an old one, silently merging two questions that
    were asked days apart. A history from before this existed has no turn
    numbers at all, which reads as 0 and leaves the counter where it started.
    """
    global turn_index
    turn_index = max((entry.get("turn") or 0) for entry in token_history) \
        if token_history else 0


class S:
    R     = "\033[0m"
    BOLD  = "\033[1m"
    DIM   = "\033[2m"
    ITAL  = "\033[3m"

    ACCENT    = "\033[38;2;217;119;87m"
    USER_CLR  = "\033[38;2;184;187;38m"
    OK        = "\033[38;2;142;192;124m"
    WARN      = "\033[38;2;250;189;47m"
    ERR       = "\033[38;2;251;73;52m"
    INFO      = "\033[38;2;131;165;152m"
    GRAY      = "\033[38;2;146;131;116m"
    WHITE     = "\033[39m"      # the terminal's own text colour: read on any background
    MUTED     = "\033[38;2;102;92;84m"
    PURPLE    = "\033[38;2;211;134;155m"
    CODE      = "\033[38;2;217;160;139m"     # code and list marks in an answer

    # A diff's rows: a line removed or added gets a background across the
    # whole row; its number, its sign and the words that changed inside it a
    # stronger one. Each names its text colour too, or a row would take the
    # terminal's. The dark greens keep red and blue low: a terminal of 256
    # colours turns them grey otherwise.
    DEL_BG    = "\033[22;48;2;96;20;32;38;2;235;219;178m"
    ADD_BG    = "\033[22;48;2;16;72;28;38;2;235;219;178m"
    DEL_WORD  = "\033[1;48;2;166;44;68;38;2;255;255;255m"
    ADD_WORD  = "\033[1;48;2;31;125;58;38;2;255;255;255m"


def use_light_background() -> None:
    """The colours made for a dark terminal, made for a light one."""
    # 4.5:1 or better on white. The accent stays: it is the logo's.
    S.USER_CLR = "\033[38;2;121;116;14m"
    S.OK       = "\033[38;2;63;125;58m"
    S.WARN     = "\033[38;2;154;103;0m"
    S.ERR      = "\033[38;2;204;36;29m"
    S.INFO     = "\033[38;2;63;116;128m"
    S.PURPLE   = "\033[38;2;160;79;125m"
    S.GRAY     = "\033[38;2;124;111;100m"
    S.CODE     = "\033[38;2;156;87;69m"
    S.DEL_BG   = "\033[22;48;2;251;223;226;38;2;30;30;30m"
    S.ADD_BG   = "\033[22;48;2;220;245;225;38;2;30;30;30m"
    S.DEL_WORD = "\033[1;48;2;243;166;177;38;2;0;0;0m"
    S.ADD_WORD = "\033[1;48;2;147;221;166;38;2;0;0;0m"


def fg_style(code: str) -> str:
    """A 24-bit text colour of `S`, in the spelling prompt_toolkit takes: `fg:#rrggbb`."""
    return "fg:#%02x%02x%02x" % tuple(map(int, code[len("\033[38;2;"):-1].split(";")))


# CSI and OSC sequences, for `HeadlessOutput` writing to a file. Its own name:
# `_ESCAPE` below is the one `wrap_cells` splits on, and is defined later.
_TERMINAL_CODES = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)")

# Every control character but newline and tab, C1 included (\x9b is a CSI on
# its own). `_TERMINAL_CODES` is not enough for text from a file or a model:
# it leaves a bare \r, which is all it takes to overwrite a line.
# The C0 and C1 controls, and the invisible characters that reorder or hide
# text (the "Trojan Source" bidi overrides and isolates, a zero-width space):
# shown, they cannot make a command read differently from what runs.
_CONTROLS = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f\u200b\u202a-\u202e\u2066-\u2069]")


def visible(text: str) -> str:
    """`text` with its control characters shown (`^[`, `^M`) instead of acted on.

    For anything printed where a person decides from what they see - a diff
    before a write, a hook command before it is trusted.
    """
    def show(match):
        code = ord(match.group())
        if code < 0x80:
            return f"^{chr(code ^ 0x40)}"
        return f"\\x{code:02x}" if code <= 0xff else f"\\u{code:04x}"
    return _CONTROLS.sub(show, text)


def _is_terminal(stream) -> bool:
    try:
        return bool(stream.isatty())
    except (AttributeError, ValueError, OSError):
        return False


class HeadlessOutput:
    """`sys.stdout` while `-p` runs a turn: silent, unless someone must see it.

    The turn draws for a person - the spinner, the thinking box, the streamed
    answer, the TPS and token lines. Under `-p` the answer is printed once at
    the end, so all of that is noise, and on a terminal it was printed twice.
    It is dropped unless `verbose`, or unless the harness is asking something
    (an approval, a question) or warning about something - see `speaking()`.

    What does get through goes to `target` (stderr). When that is not a
    terminal - a log file, a pipe - it is written as plain text: no colour
    codes, and none of the lines that are only ever redrawn in place.
    """

    def __init__(self, target, verbose: bool = False):
        self.target = target
        self.verbose = verbose
        self.loud = 0
        self.plain = not _is_terminal(target)

    def write(self, text) -> int:
        text = str(text)
        if not (self.verbose or self.loud):
            return len(text)
        out = text
        if self.plain:
            out = _TERMINAL_CODES.sub("", out)
            if "\r" in out:
                # A spinner frame or a TPS counter: rewritten with `\r` and
                # never finished with a newline. In a file it is just litter.
                out = out.rsplit("\r", 1)[1]
                if not out.endswith("\n"):
                    out = ""
        if out:
            self.target.write(out)
        return len(text)

    def flush(self) -> None:
        try:
            self.target.flush()
        except (AttributeError, ValueError, OSError):
            pass

    def isatty(self) -> bool:
        return False

    @property
    def encoding(self) -> str:
        return getattr(self.target, "encoding", None) or "utf-8"

    def fileno(self) -> int:
        return self.target.fileno()

    def __getattr__(self, name):
        return getattr(self.target, name)


class speaking:
    """Let what is printed inside this block through a `HeadlessOutput`.

    For the few things a person running `-p` has to see: an approval box, a
    question, a retry. Does nothing on an ordinary stdout.
    """

    def __enter__(self):
        import sys
        self.out = sys.stdout
        if isinstance(self.out, HeadlessOutput):
            self.out.loud += 1
        return self

    def __exit__(self, *_):
        if isinstance(self.out, HeadlessOutput):
            self.out.loud -= 1
        return False


_WIDTH_OVERRIDE = 0          # set by `narrowed`; 0 means the terminal's own

# The panel on the right (`sidebar.py`): shown only on a terminal at least this
# big, and only on one that can be drawn on by position (`sidebar_capable`).
# Width and threshold follow opencode's: 42 columns, on a terminal wider than 120.
SIDEBAR = True
SIDEBAR_WIDTH = 42
SIDEBAR_MIN_COLUMNS = 121
SIDEBAR_MIN_ROWS = 20
# What it shows between the title and the folder, top to bottom; one left out is
# off. A short panel loses the last ones first. Drawn by `sidebar.SECTIONS`.
SIDEBAR_SECTIONS = ["context", "todo", "agents", "jobs", "mcp", "files"]
# The person's own sections, by the name that list has for each (`_own_sections`).
# Not a setting `/set` can write: only `sidebar.json` holds them.
SIDEBAR_CUSTOM: dict = {}
# Off until the interactive session lets it draw (`sidebar.release`), so `-p`
# and the subcommands keep the full width; off again while startup asks and
# connects (`sidebar.hold`).
_sidebar_held = True


@functools.lru_cache(maxsize=None)
def _console_window() -> str:
    """Windows: the class of this console's window, "" when there is none.

    `PseudoConsoleWindow` is the stand-in a console has when a terminal program
    draws it - Windows Terminal, VS Code - rather than a window of its own.
    """
    if CURRENT_OS != "Windows":
        return ""
    try:
        import ctypes
        kernel32, user32 = ctypes.WinDLL("kernel32"), ctypes.WinDLL("user32")
        kernel32.GetConsoleWindow.restype = ctypes.c_void_p
        user32.GetClassNameW.argtypes = (ctypes.c_void_p, ctypes.c_wchar_p, ctypes.c_int)
        name = ctypes.create_unicode_buffer(256)
        user32.GetClassNameW(kernel32.GetConsoleWindow(), name, len(name))
        return name.value
    except Exception:
        return ""


def sidebar_capable() -> bool:
    """A terminal the panel can be drawn on: a real one, and not a legacy console.

    The old Windows console and `dumb` terminals get no panel at all rather
    than a broken one. Windows Terminal says who it is with `WT_SESSION`, but
    not when it was opened as the default terminal (microsoft/terminal#13006).
    """
    if os.environ.get("TERM", "") == "dumb":
        return False
    if (CURRENT_OS == "Windows" and not os.environ.get("WT_SESSION")
            and _console_window() != "PseudoConsoleWindow"):
        return False
    try:
        return os.isatty(1)
    except Exception:
        return False


def sidebar_shown(size=None) -> bool:
    """Whether the panel is on screen at `size` (the terminal's, by default)."""
    if not SIDEBAR or _sidebar_held or not sidebar_capable():
        return False
    try:
        size = size or shutil.get_terminal_size()
    except Exception:
        return False
    return size.columns >= SIDEBAR_MIN_COLUMNS and size.lines >= SIDEBAR_MIN_ROWS


def tw() -> int:
    """Columns the transcript is laid out in: the terminal's, less the panel."""
    if _WIDTH_OVERRIDE > 0:
        return _WIDTH_OVERRIDE
    try:
        size = shutil.get_terminal_size()
    except Exception:
        return 80
    # Two columns of gutter before the panel's rule, or a frame drawn to the
    # full width stands flush against it.
    return size.columns - SIDEBAR_WIDTH - 2 if sidebar_shown(size) else size.columns


class narrowed:
    """Make `tw` answer `width` inside this block, for text drawn in a box.

    The renderer lays everything out against `tw` - a code block's border runs
    to it - so text rendered for a panel narrower than the terminal has to be
    rendered against the panel, not cut down afterwards.
    """

    def __init__(self, width: int):
        self.width = max(1, int(width))

    def __enter__(self):
        global _WIDTH_OVERRIDE
        self.before, _WIDTH_OVERRIDE = _WIDTH_OVERRIDE, self.width
        return self

    def __exit__(self, *_):
        global _WIDTH_OVERRIDE
        _WIDTH_OVERRIDE = self.before
        return False


def th() -> int:
    """Terminal rows. The companion to `tw`, and needed for the same reason:
    anything printed taller than this scrolls off the top before it is read."""
    try:
        return shutil.get_terminal_size().lines
    except Exception:
        return 24


_ESCAPE = re.compile(r'(\033\[[0-9;?]*[A-Za-z])')


def cell_width(char: str) -> int:
    """How many terminal cells one character takes: 2, 1, or none at all."""
    if unicodedata.combining(char) or char in "\u200b\u200d\ufe0e\ufe0f":
        return 0
    return 2 if unicodedata.east_asian_width(char) in "WF" else 1


# The C1 controls too (\x9b is a CSI on its own), and the bidi ones, which would
# turn round what is drawn beside the row.
_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f\u202a-\u202e\u2066-\u2069]+")


def clip_cells(text: str, width: int) -> str:
    """`text` on one row of at most `width` cells, ending in "…" when cut.

    Control characters become a space: a newline or an escape in a command or
    a todo, drawn by position, would land outside the row it was given.
    Measured in cells, so a cut before a Hangul syllable never overflows.
    """
    out, used = [], 0
    for char in _CONTROL.sub(" ", text):
        cells = cell_width(char)
        if used + cells > width:
            while out and used + 1 > width:
                used -= cell_width(out.pop())
            return "".join(out) + "…" if width > 0 else ""
        out.append(char)
        used += cells
    return "".join(out)


def wrap_cells(text: str, width: int, by_word: bool = False,
               joins: list | None = None) -> list[str]:
    """`text` as rows no wider than `width` cells, for a line drawn in a gutter.

    A terminal wraps a long line by itself, and the row it starts has nothing
    in front of it: `│ a long thought` came out with the `│` on the first row
    only, so every row after it read as text from outside the box. Cut here
    instead, each row can be given its own gutter.

    Measured in cells, not characters - Hangul and CJK take two - and with
    colour codes counted as nothing. `by_word` breaks at a space where the row
    has one, which is right for prose and wrong for a command's output.

    `joins`, when given, is filled with what each cut took: a space, or
    nothing. `joins[i]` puts row `i` and row `i + 1` back together as they were.
    """
    width = max(1, width)
    took = joins if joins is not None else []
    rows, row, used, gap = [], "", 0, None
    for piece in _ESCAPE.split(text.expandtabs(8)):
        if _ESCAPE.fullmatch(piece):
            row += piece
            continue
        for char in piece:
            cells = cell_width(char)
            if used + cells > width:
                if by_word and char == " ":
                    rows.append(row)
                    took.append(" ")
                    row, used, gap = "", 0, None
                    continue                      # the space the row broke on
                if by_word and gap is not None:
                    rows.append(row[:gap])
                    took.append(" ")
                    row = row[gap + 1:]
                    used = sum(cell_width(c) for c in _ESCAPE.sub("", row))
                else:
                    rows.append(row)
                    took.append("")
                    row, used = "", 0
                gap = None
            if by_word and char == " ":
                gap = len(row)
            row += char
            used += cells
    if row or not rows:
        rows.append(row)
    return rows


_SURROGATE_PATTERN = re.compile(r'[\ud800-\udfff]')


def _console_encodings() -> list[str]:
    """What the console might actually be handing over, most likely first.

    UTF-8 is tried first on purpose: a legacy code page will happily decode
    almost any byte into mojibake, so guessing it before UTF-8 would quietly
    corrupt text that was fine.
    """
    candidates = ["utf-8"]
    if CURRENT_OS == "Windows":
        try:
            import ctypes
            for code_page in (ctypes.windll.kernel32.GetConsoleCP(),
                              ctypes.windll.kernel32.GetACP()):
                if code_page:
                    candidates.append(f"cp{code_page}")
        except Exception:
            pass
    try:
        import locale
        preferred = locale.getpreferredencoding(False)
        if preferred:
            candidates.append(preferred)
    except Exception:
        pass

    seen, ordered = set(), []
    for encoding in candidates:
        key = encoding.lower().replace("-", "")
        if key not in seen:
            seen.add(key)
            ordered.append(encoding)
    return ordered


def safe_text(text):
    """Repair console input that arrived as surrogate escapes.

    In Python's UTF-8 mode `sys.stdin` is read as UTF-8 with the
    `surrogateescape` error handler. On a Windows console that hands over cp949
    (or any other legacy code page) bytes, Korean input therefore comes back as
    lone surrogates. Those cannot be encoded again, so the moment such a string
    enters the conversation both `json.dump` and the request to Ollama raise
    `UnicodeEncodeError` - and every later turn fails too, because the bad
    string is still sitting in the history.

    The escaped bytes are not lost: encoding them back recovers the original
    bytes, which then decode properly.
    """
    if not isinstance(text, str) or not _SURROGATE_PATTERN.search(text):
        return text
    try:
        raw = text.encode("utf-8", "surrogateescape")
    except UnicodeEncodeError:
        return _SURROGATE_PATTERN.sub(" ", text)

    for encoding in _console_encodings():
        try:
            return raw.decode(encoding)
        except (UnicodeDecodeError, LookupError):
            continue
    return _SURROGATE_PATTERN.sub(" ", text)


def repair_messages(messages: list[dict]) -> list[dict]:
    """Repair the conversation in place so it can always be encoded.

    Repairing rather than copying is deliberate: a broken string left in the
    history would fail on every later turn as well, and the conversation would
    stay stuck until it was cleared.
    """
    for message in messages:
        content = message.get("content", "")
        repaired = safe_text(content)
        if repaired is not content:
            message["content"] = repaired
    return messages


def _hr(char: str = "─", width: int = 0, style: str = S.MUTED) -> str:
    w = width or max(1, tw() - 6)
    return f"{style}{char * w}{S.R}"


# ---------------------------------------------------------------------------
# settings you can change without editing this file
# ---------------------------------------------------------------------------
#
# Everything above was a source edit away. That is fine for the person who
# wrote it and useless for anybody else: an installed copy's `config.py` is
# somewhere under site-packages, editing it is lost on the next upgrade, and
# "change NUM_CTX" should not mean "find and edit a Python file".
#
# `/set` writes the ones that were changed to `~/.aetheris/settings.json`, and
# they are applied over the defaults above at import. Only the deviations are
# recorded, so a default that improves in a later version still reaches anyone
# who never overrode it - writing all of them out would freeze this file's
# values forever the first time somebody changed one.
#
# What is settable is *derived*, not listed: an UPPER_CASE name here holding a
# bool, number, string or list is a setting. So a setting added above is
# settable the moment it exists, and there is no second table to drift out of
# step (invariant 5.1, applied to settings rather than tools). The exceptions
# are named instead, because they are far fewer and far more stable.

SETTINGS_FILE = paths.state("settings.json")
# The SIDEBAR settings are kept apart, in a file short enough to edit by hand.
SIDEBAR_FILE = paths.state("sidebar.json")


def _file_of(name: str) -> str:
    """The file a setting is saved in."""
    return SIDEBAR_FILE if name.startswith("SIDEBAR") else SETTINGS_FILE


_NOT_A_SETTING = frozenset({
    # Facts about the machine, not choices.
    "CURRENT_OS", "PROMPT_TOOLKIT_AVAILABLE", "TREE_SITTER_AVAILABLE",
    # Owned by a command of their own.
    "MODEL", "SESSION_TITLE", "CUSTOM_PERSONA",
    # Live state that happens to be spelled in capitals.
    "LOADED_SKILLS", "TODOS", "POLICY_AUTO_ALLOW", "DEEPTHINK_READONLY", "SUBAGENT_DEPTH",
    "SUBAGENT_QUIET", "UNATTENDED",
    "TDD_LOCK", "LOADED_MCP_SERVERS", "ATTACCA_SESSION", "ATTACCA_CURSOR",
    "ATTACCA_JOB", "ADDED_DIRS",
    # Where the person's own files live. `AETHERIS_HOME` moves all of them
    # together; moving one by hand splits a memory or a session list in two.
    "MEMORY_FILE", "HISTORY_FILE", "SESSION_DIR", "NOTES_DIR",
    # Invariant 5.9: these two are anchors that `tools`, `llm_client` and `tui`
    # each test with `startswith`. They are a protocol, not a preference.
    "TOOL_ERROR_PREFIX", "TOOL_REFUSAL_PREFIX",
    # This machinery's own bookkeeping. Listing the settings file among the
    # settings would offer to move it with a command that writes to it.
    "SETTINGS_FILE", "SIDEBAR_FILE", "SETTINGS_APPLIED", "SETTINGS_PROBLEMS",
})

_TRUE = ("on", "true", "yes", "y", "1")
_FALSE = ("off", "false", "no", "n", "0")

# The one kind the current value cannot describe: a number that may also be
# absent. Absent is not zero - temperature 0 and "the model's own temperature"
# are different requests - so these hold None until somebody sets one, and the
# type they take is written here because None has none.
_OPTIONAL_NUMBERS = {"OLLAMA_TEMPERATURE": float, "OLLAMA_SEED": int}
_UNSET = ("", "none", "unset", "off")


def settable() -> dict:
    """Every setting `/set` may change, with the value it has right now."""
    return {name: value for name, value in sorted(globals().items())
            if name.isupper() and not name.startswith("_")
            and name not in _NOT_A_SETTING
            and (isinstance(value, (bool, int, float, str, list))
                 or name in _OPTIONAL_NUMBERS)}


# The numbers that break something outside a range, not just look odd: a
# panel narrower than its own frame never finishes shortening its footer, and
# a port above 65535 cannot be listened on.
_BOUNDS = {
    "SIDEBAR_WIDTH": (20, None),
    "REMOTE_PORT": (1, 65535),
    "SECRET_ASK_TIMEOUT": (1, None),
}


# Settings that take one of a few words, or a list of them.
_CHOICES = {"SECRET_USE": ("ask", "blind", "deny"),
            "SIDEBAR_SECTIONS": tuple(SIDEBAR_SECTIONS)}


def parse_setting(name: str, raw) -> tuple:
    """What was typed, in the type the setting already has. (value, problem).

    The current value is the schema. There is nothing to declare and nothing to
    keep in step: a number stays a number, `on` and `off` are the only spellings
    of a switch, and a list is written with commas.
    """
    current = globals().get(name)
    text = raw.strip() if isinstance(raw, str) else raw

    if name in _OPTIONAL_NUMBERS:
        if text is None or str(text).strip().lower() in _UNSET:
            return None, ""
        kind = _OPTIONAL_NUMBERS[name]
        try:
            value = kind(str(text)) if kind is int else float(text)
        except (TypeError, ValueError):
            label = "a whole number" if kind is int else "a number"
            return None, f"{name} is {label} or none, not '{raw}'"
        if not math.isfinite(value):
            return None, f"{name} is a finite number, not '{raw}'"
        if value < 0:
            return None, f"{name} cannot be negative"
        return value, ""

    if isinstance(current, bool):           # before int - a bool *is* an int
        if isinstance(text, bool):
            return text, ""
        spelling = str(text).strip().lower()
        if spelling in _TRUE:
            return True, ""
        if spelling in _FALSE:
            return False, ""
        return None, f"{name} is on or off, not '{raw}'"

    if isinstance(current, (int, float)):
        try:
            # Python's own parsers take `1_0` for 10; nobody types that meaning it.
            if "_" in str(text):
                raise ValueError(text)
            value = int(str(text)) if isinstance(current, int) else float(str(text))
        except (TypeError, ValueError):
            kind = "a whole number" if isinstance(current, int) else "a number"
            return None, f"{name} is {kind}, not '{raw}'"
        # None of these mean anything below zero, and a negative one fails much
        # later and somewhere else - a timeout that never waits, a ceiling that
        # trims everything. Above zero only the few that have a real bound are
        # second-guessed (`_BOUNDS`): this file was always editable by hand and
        # the same latitude belongs here.
        if not math.isfinite(value):
            return None, f"{name} is a finite number, not '{raw}'"
        if value < 0 or str(text).strip().startswith("-"):
            return None, f"{name} cannot be negative"
        low, high = _BOUNDS.get(name, (0, None))
        if value < low or (high is not None and value > high):
            return None, (f"{name} is {low} or more" if high is None
                          else f"{name} is between {low} and {high}")
        return value, ""

    if isinstance(current, list):
        parts = (list(text) if isinstance(text, list)
                 else [part.strip() for part in str(text).split(",") if part.strip()])
        if name in _CHOICES:
            known = [*_CHOICES[name], *(SIDEBAR_CUSTOM if name == "SIDEBAR_SECTIONS" else ())]
            parts = list(dict.fromkeys(str(part).strip().lower() for part in parts))
            unknown = [part for part in parts if part not in known]
            if unknown:
                return None, (f"{name} takes any of {', '.join(known)}, "
                              f"not '{', '.join(unknown)}'")
        return parts, ""

    if name in _CHOICES:
        spelling = str(text).strip().lower()
        if spelling not in _CHOICES[name]:
            return None, f"{name} is one of {', '.join(_CHOICES[name])}, not '{raw}'"
        return spelling, ""

    return str(text), ""


# The kinds of section a person can make, and the seconds between looks at each.
_OWN_KINDS = {"command": 10, "file": 2, "text": 1}


def _own_section(entry) -> tuple:
    """One entry of `SIDEBAR_CUSTOM`, its defaults filled in. (section, problem)."""
    kinds = [kind for kind in _OWN_KINDS if kind in entry] if isinstance(entry, dict) else []
    if len(kinds) != 1:
        return {}, "takes one of command, file or text"
    kind = kinds[0]
    unknown = sorted(set(entry) - {kind, "every", "lines", "from"})
    if unknown:
        return {}, f"takes every, lines and from beside {kind}, not {', '.join(unknown)}"
    section = {"kind": kind, "value": entry[kind], "every": entry.get("every", _OWN_KINDS[kind]),
               "lines": entry.get("lines", 10), "from": entry.get("from", "start")}
    if not isinstance(section["value"], str) or not section["value"].strip():
        return {}, f"{kind} is not text"
    if type(section["every"]) not in (int, float) or not 1 <= section["every"] <= 1e9:
        return {}, "every is a number of seconds, 1 or more"
    if type(section["lines"]) is not int or section["lines"] < 1:
        return {}, "lines is a whole number, 1 or more"
    if section["from"] not in ("start", "end"):
        return {}, "from is start or end"
    return section, ""


def _own_sections(raw) -> dict:
    """`SIDEBAR_CUSTOM` as `sidebar.json` has it, checked: {name: section}.

    One that is wrong is kept, holding only its problem: the panel says it in
    its place, and the list that names it still counts.
    """
    if not isinstance(raw, dict):
        SETTINGS_PROBLEMS.append(f"SIDEBAR_CUSTOM in {SIDEBAR_FILE} is not a JSON object, "
                                 "so it is ignored")
        return {}
    found = {}
    for title, entry in raw.items():
        name = title.strip().lower()
        section, problem = {}, ""
        if name in _CHOICES["SIDEBAR_SECTIONS"] or name in found:
            problem = "there is already a section of that name"
        else:
            section, problem = _own_section(entry)
            if not name or "," in name:
                problem = "a name is not empty and has no comma"
            found[name] = {"title": title.strip(), "problem": problem, **section}
        if problem:
            SETTINGS_PROBLEMS.append(f"'{title}' in SIDEBAR_CUSTOM in {SIDEBAR_FILE}: {problem}")
    return found


_saved: dict = {}           # what the two files hold: only what was changed


def saved_settings() -> dict:
    """Only what was changed - which is all `settings.json` and `sidebar.json` hold."""
    return dict(_saved)


def defaults() -> dict:
    """What this file says, before `settings.json` had a say."""
    return dict(_DEFAULTS)


def back_up_settings() -> None:
    """Copy the two files, where they read well. Called at start-up, not on import."""
    for path in (SETTINGS_FILE, SIDEBAR_FILE):
        atomic.forget_copy(path)
        data = atomic.read_object(path)
        if data is not None and os.path.exists(path):
            atomic.back_up(path, data)


def _record(path: str, name: str) -> str:
    """Change one entry of a settings file: `name` as it is saved now, or gone.

    Read again and one entry changed: writing `_saved` whole erased what this
    version does not know (a newer version's setting, a typo) and a `/set`
    another running Aetheris made after this one started. Returns where a file
    that could not be read was kept, or "".
    """
    data = atomic.read_object(path)
    if data is None:            # unreadable: `write_json` keeps it beside the new one
        data = (atomic.read_object(path + atomic.BACKUP)
                or {key: value for key, value in _saved.items() if _file_of(key) == path})
    data = {key: value for key, value in data.items() if str(key).strip().upper() != name}
    if name in _saved and _file_of(name) == path:
        data[name] = _saved[name]
    kept = atomic.write_json(path, data)
    atomic.back_up(path, data)
    return kept


def set_setting(name: str, raw) -> tuple:
    """Change a setting now and for the next session. Returns (ok, message)."""
    name = (name or "").strip().upper()
    if name not in settable():
        return False, (f"'{name}' is not a setting that can be changed here - "
                       "/set on its own lists the ones that can")

    if isinstance(raw, str) and raw.strip().lower() in ("default", "reset"):
        value = _DEFAULTS[name]
    else:
        value, problem = parse_setting(name, raw)
        if problem:
            return False, problem

    globals()[name] = value
    before = dict(_saved)
    if value == _DEFAULTS.get(name):
        _saved.pop(name, None)      # back to the default: stop recording it
    else:
        _saved[name] = value

    path = _file_of(name)
    try:
        paths.ensure_home()
        kept = _record(path, name)
        if kept:
            return True, f"{path}; the one that was there could not be read and is kept as {kept}"
    except Exception as error:
        _saved.clear()
        _saved.update(before)       # as the file still has it
        return True, (f"changed for this session only - {path} could "
                      f"not be written ({error})")
    try:
        # 1.5.0 kept the sidebar's in settings.json, which is still read: an
        # old value left there would come back once sidebar.json has none.
        if path != SETTINGS_FILE and any(str(key).strip().upper() == name
                                         for key in atomic.read_object(SETTINGS_FILE) or ()):
            _record(SETTINGS_FILE, name)
    except Exception as error:
        return True, (f"{path}; an older value is still in {SETTINGS_FILE}, which could "
                      f"not be written ({error})")
    return True, path


def load_saved_settings() -> list:
    """Apply `settings.json`, then `sidebar.json`, over the defaults.

    Returns the names they changed. The sidebar's settings are read from both,
    and `sidebar.json` wins: 1.5.0 kept them in `settings.json`.
    """
    # What was skipped is said at start-up: a SANDBOX the file says is on but
    # cannot be read stays off, and the person believes in it.
    SETTINGS_PROBLEMS.clear()
    return _load(SETTINGS_FILE, "setting") + _load(SIDEBAR_FILE, "sidebar setting")


def _load(path: str, kind: str) -> list:
    """Apply one settings file. Returns the names it changed.

    It fails open, one entry at a time: a setting this version no longer has,
    or a value of the wrong type, is skipped and the rest are applied. For a
    file that cannot be read at all its copy is used, and with none every
    default is as written above - the harness must still start.
    """
    global SIDEBAR_CUSTOM
    try:
        data, problem = atomic.read_or_backup(path, renew=False)    # an import writes nothing
    except FileNotFoundError:
        return []
    if data is None:
        SETTINGS_PROBLEMS.append(f"{problem}, so every {kind} is at its default")
        return []
    if problem:
        SETTINGS_PROBLEMS.append(problem)

    if path == SIDEBAR_FILE:
        # First, wherever it stands in the file: the list of sections names these.
        for name in [key for key in data if key.strip().upper() == "SIDEBAR_CUSTOM"]:
            SIDEBAR_CUSTOM = _own_sections(data.pop(name))

    applied = []
    allowed = settable()
    for name, value in data.items():
        name = str(name).strip().upper()
        if name not in allowed or (path == SIDEBAR_FILE and _file_of(name) != path):
            # Said, not dropped: a misspelt name otherwise does nothing in
            # silence. Left in the file for the version that knows it.
            SETTINGS_PROBLEMS.append(
                f"{name} in {path} is ignored: it goes in {SIDEBAR_FILE}"
                if name == "SIDEBAR_CUSTOM" else
                f"{name} in {path} is not a {kind} this version knows, so it is ignored")
            continue
        parsed, problem = parse_setting(name, value)
        if problem:
            SETTINGS_PROBLEMS.append(f"{name} in {path} was skipped ({problem}), "
                                     f"so it is {globals()[name]!r}")
            continue
        globals()[name] = parsed
        # Only a *deviation* is kept, which is the whole point of the file (see
        # the note above): re-recording a value that has since become the
        # default would pin it there and stop a later version's better default
        # from ever reaching anyone who once changed the setting and changed it
        # back through a version where the two happened to differ.
        if parsed == _DEFAULTS.get(name):
            _saved.pop(name, None)
        else:
            _saved[name] = parsed
        applied.append(name)
    return applied


# The defaults are whatever this file says, captured before the saved file gets
# a say - so "back to the default" means this file's value, not the last one
# that happened to be written down.
_DEFAULTS = settable()
SETTINGS_PROBLEMS: list = []
SETTINGS_APPLIED = load_saved_settings()


# --- per-agent state -----------------------------------------------------------
# Live state that belongs to the agent doing the work, not to the process. Two
# sub-agents run at once, or one in the background while the conversation goes
# on, and each needs its own: a depth of 1 read by the main loop would make it
# act as a sub-agent, and an allow rule's "yes" set by one thread would let
# another thread's call through unasked. A context variable per name, read and
# written as an attribute of this module like everything else; a thread
# started with `contextvars.copy_context().run` begins with its parent's values.
_PER_AGENT = {
    "SUBAGENT_DEPTH": 0,          # how deep we currently are
    "POLICY_AUTO_ALLOW": False,   # set per call by dispatch_tool
    "SUBAGENT_QUIET": False,      # a sub-agent beside others: its stream is not drawn
    "UNATTENDED": False,          # nobody can be asked: an approval is a refusal
}


def _per_agent(name: str, default) -> property:
    var = contextvars.ContextVar(f"aetheris_{name.lower()}", default=default)
    return property(lambda _module: var.get(), lambda _module, value: var.set(value))


class _Config(types.ModuleType):
    pass


for _name, _default in _PER_AGENT.items():
    setattr(_Config, _name, _per_agent(_name, _default))
sys.modules[__name__].__class__ = _Config
