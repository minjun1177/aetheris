import platform
import os
import re

from aetheris import toolspec

from aetheris.skills import skills_catalog_prompt
from aetheris.agents import catalog_prompt as agents_catalog_prompt
from aetheris.mcp_client import mcp_tools_prompt
from aetheris import hooks as _hooks
from aetheris import vault

CURRENT_OS = platform.system()

# The names an instructions file goes by, in the order one directory's are
# preferred: only the first that exists in a directory is read.
# `.claude/CLAUDE.md` is Claude Code's other place for a project's CLAUDE.md.
CONTEXT_FILES = ("CONVENTIONS.md", ".clauderc", "AGENTS.md", "CLAUDE.md",
                 os.path.join(".claude", "CLAUDE.md"))
# Read beside the directory's instructions file, not instead of it: Claude
# Code's file for what one person keeps out of version control.
LOCAL_FILE = "CLAUDE.local.md"
CONTEXT_FILE_MAX_CHARS = 20000      # per file; a pasted manual is not a convention
IMPORT_DEPTH = 4                    # `@path` inside an import, as far as Claude Code follows
# All of one build's imports together: a cloned file naming a thousand others
# must not turn every request into megabytes nobody can compact.
IMPORT_MAX_FILES = 40
IMPORT_MAX_CHARS = 4 * CONTEXT_FILE_MAX_CHARS


def _claude_md(filename: str) -> bool:
    return os.path.basename(filename).startswith("CLAUDE.")


def _first_in(directory: str) -> str:
    from aetheris import config
    for filename in CONTEXT_FILES:
        if not config.READ_CLAUDE_MD and _claude_md(filename):
            continue
        path = os.path.join(directory, filename)
        if os.path.isfile(path):
            return path
    return ""


def _removed() -> tuple:
    """The built-in tools `--disallowedTools` took out of sight."""
    from aetheris import permissions
    return tuple(tool.name for tool in toolspec.TOOLS if permissions.removed(tool.name))


def _project_root() -> str:
    """The top of the git working tree around the working directory, or the
    working directory itself."""
    here = os.path.realpath(os.getcwd())
    try:
        from aetheris import git_ops
        root = git_ops.repo_root(here)
    except Exception:
        root = ""
    root = os.path.realpath(root) if root else here
    # A repository at the home folder or above it (dotfiles) is not a
    # project: it would let a downloaded folder's file reach `~/.ssh`.
    home = os.path.realpath(os.path.expanduser("~"))
    if root != here and _inside(home, root):
        return here
    return root if _inside(here, root) else here


def _inside(path: str, root: str) -> bool:
    """Whether `path` is `root` or below it. Both already resolved."""
    try:
        return os.path.normcase(os.path.commonpath([path, root])) == os.path.normcase(root)
    except ValueError:              # another drive, on Windows
        return False


def _protected() -> set:
    """The harness's own key files, which no instructions file may bring in."""
    from aetheris import mcp_oauth, providers
    return {os.path.realpath(providers.CONFIG_PATH), os.path.realpath(mcp_oauth.TOKEN_PATH)}


def context_files() -> list:
    """(scope, path) for every instructions file that applies here, broadest first.

    The person's own, in the harness's home, which follows them into every
    project; then one per directory from the top of the git working tree down
    to the current directory. Only the current directory's used to be read, so
    a terminal opened in `src/` lost the repository's AGENTS.md, and nothing
    said how the person likes to work in every project at once. Most specific
    last, so where two disagree the nearer one has the last word.
    """
    from aetheris import paths
    found = []
    own = _first_in(paths.home())
    if own:
        found.append(("yours", own))
    here = os.path.realpath(os.getcwd())
    root = _project_root()
    directories = [here]
    while os.path.normcase(directories[-1]) != os.path.normcase(root):
        parent = os.path.dirname(directories[-1])
        if parent == directories[-1]:
            break
        directories.append(parent)
    for directory in reversed(directories):
        path = _first_in(directory)
        if path and path != own:
            found.append(("project", path))
        local = os.path.join(directory, LOCAL_FILE)
        from aetheris import config
        if config.READ_CLAUDE_MD and os.path.isfile(local):
            found.append(("project", local))
    return found


# `@path` at the start of a line or after a space - not `me@example.com` - and
# never inside a code span or a fenced block, where it is an example.
_IMPORT = re.compile(r"(?:^|(?<=\s))@((?:~|\.{1,2})?/?[^\s`]+)")
_FENCE = re.compile(r"^\s*(```|~~~).*?^\s*\1", re.MULTILINE | re.DOTALL)
_SPAN = re.compile(r"`[^`\n]*`")


def _imports(text: str, owner: str, root: str, seen: set, budget: dict,
             depth: int = 1) -> list:
    """(path, text) for each file `text` imports with `@path`, and theirs.

    Relative to the file that names it. A project's file imports only from
    inside the project (`root`): it arrives with a clone, and an import is a
    way to put any file on the machine into what is sent to the provider. The
    harness's own key files are never imported, from anywhere. `budget` is
    what is left of the build's total; once spent, `budget["cut"]` is set.
    """
    if depth > IMPORT_DEPTH:
        return []
    protected = _protected()
    plain = _SPAN.sub("", _FENCE.sub("", text))
    found = []
    for name in _IMPORT.findall(plain):
        name = name.rstrip(".,;:)!?")
        path = os.path.realpath(os.path.join(os.path.dirname(owner), os.path.expanduser(name)))
        if path in seen or path in protected or not os.path.isfile(path):
            continue
        if root and not _inside(path, root):
            continue
        if budget["files"] <= 0 or budget["chars"] <= 0:
            budget["cut"] = True
            break
        seen.add(path)
        budget["files"] -= 1
        try:
            with open(path, "r", encoding="utf-8-sig", errors="replace") as handle:
                body = handle.read(CONTEXT_FILE_MAX_CHARS + 1)
        except OSError:
            continue
        if len(body) > CONTEXT_FILE_MAX_CHARS:
            body = body[:CONTEXT_FILE_MAX_CHARS] + "\n... (cut here - the rest was too long)"
        if len(body) > budget["chars"]:
            body, budget["cut"] = body[:budget["chars"]], True
        budget["chars"] -= len(body)
        found.append((path, body))
        found += _imports(body, path, root, seen, budget, depth + 1)
    return found


def load_context_file() -> str:
    """Every file `context_files` finds, as the system prompt's last section."""
    sections = []
    # Resolved, as the paths from `context_files` are: measured from the
    # working directory as spelled, an 8.3 or symlinked one, every label began
    # with a run of `..` through directories nobody is in.
    here = os.path.realpath(os.getcwd())
    files = context_files()
    root = _project_root()
    seen = {os.path.realpath(path) for _, path in files}
    protected = _protected()
    budget = {"files": IMPORT_MAX_FILES, "chars": IMPORT_MAX_CHARS, "cut": False}
    for scope, path in files:
        # A project's file arrives with a clone, and git keeps symlinks: one
        # named CLAUDE.md can point at any file on the machine.
        real = os.path.realpath(path)
        if real in protected or (scope != "yours" and not _inside(real, root)):
            continue
        try:
            with open(path, "r", encoding="utf-8-sig", errors="replace") as f:
                text = f.read(CONTEXT_FILE_MAX_CHARS + 1)
        except OSError:
            continue
        if not text.strip():
            continue
        if len(text) > CONTEXT_FILE_MAX_CHARS:
            text = text[:CONTEXT_FILE_MAX_CHARS] + "\n... (cut here - the rest was too long)"
        if scope == "yours":
            heading = "### YOUR USER'S OWN INSTRUCTIONS (every project)"
        else:
            try:
                shown = os.path.relpath(path, here)
            except ValueError:
                shown = path
            heading = f"### PROJECT CONVENTIONS ({shown})"
        sections.append(f"{heading}:\n{text.strip()}\n")
        for imported, body in _imports(text, path, "" if scope == "yours" else root, seen, budget):
            if body.strip():
                sections.append(f"#### Imported by it ({imported}):\n{body.strip()}\n")
    if budget["cut"]:
        sections.append(f"... (more imports skipped: they are capped at {IMPORT_MAX_FILES} files "
                        f"and {IMPORT_MAX_CHARS:,} characters in all)\n")
    return ("\n\n" + "\n".join(sections)) if sections else ""

def summarizeprompt() -> str:
    # The summary is all that survives compaction, so it is asked for in the
    # shape the work needs to resume: a free-form "summary" kept the topic and
    # lost the file paths, the failing test and the next step.
    return """
  Summarize the conversation below so that the work can carry on from your summary alone - nothing else from it will be kept. Use these headings, and leave out any heading that has nothing under it:

  Goal: the user's goal, with every constraint, preference and instruction they gave about how to do it.
  Decisions: what was decided and why, including approaches that were tried and dropped.
  Files: each file created or changed - its path and what changed in it.
  Commands and results: what was run (builds, tests, scripts) and the results it showed, including failures that are not fixed yet.
  Current state: where the work stands right now.
  Next steps: what is still open, in the order it should be done.

  Write paths, names, identifiers, error messages and numbers exactly as they appeared - never paraphrase them. Be brief about what is finished and complete about what is not. Respond ONLY with the summary.\n\n
"""

def titleprompt() -> str:
    return """
  Read the conversation below and write a short title for it, in the language the user writes in.
  Rules: 2~6 words, no quotes, no trailing punctuation, no prefix like "Title:". Describe the topic, not the roles.
  Respond ONLY with the title itself on a single line.


"""

# The handful of rules that describe *how* a tool is called, rather than how to
# behave. Everything else in the rules applies to both protocols, so it is
# written once and shared - see `tool_rules`.
_TEXT_PROTOCOL = """2. If you need to use a tool to get more information, you MUST use the following exact format:
   <tool_call>
   {"name": "tool_name", "arguments": {"parameter_name": "value"}}
   </tool_call>
3. When a parameter carries file contents, code, or any other long text, do NOT put it in the JSON. Send it as a raw block after the JSON instead:
   <tool_call>
   {"name": "write_file", "arguments": {"filepath": "game.py"}}
   <content>
   import random

   print("Guess the number!")
   </content>
   </tool_call>
   Inside a raw block write the text EXACTLY as it must appear in the file: real line breaks, real quotes, real backslashes, no escaping of any kind. This is the reliable way to write a file - escaping a whole file into a JSON string goes wrong far too easily.
   The block tags are <content> for write_file, edit_notebook, run_python and update_todos, <old_content> / <new_content> for edit_file, <edits> for multi_edit, and <stdin> for run_cmd, send_input and run_python. Everything else (the file path, the command, flags, short values) stays in the JSON.
   To try out a program you just wrote, run it and then answer its prompts one at a time. run_cmd returns what it printed plus a session id, you read the prompt, and send_input answers it:
   <tool_call>
   {"name": "run_cmd", "arguments": {"command": "python3 game.py"}}
   </tool_call>
   ... the result shows the program's output and [Waiting] with session "s1" ...
   <tool_call>
   {"name": "send_input", "arguments": {"session": "s1"}}
   <stdin>
   50
   </stdin>
   </tool_call>
   Answer what the program actually asked, based on the output you just read. Keep going until it exits, then call end_process if it is still running."""

_NATIVE_PROTOCOL = """2. When you need a tool, call it through the tool interface supplied with this request. Do not describe a call in your reply text, and never use a tool that was not supplied.
3. Long values - a whole file body, a block of code, several lines of input - go straight into the tool's own parameter, written exactly as they should appear. Nothing needs escaping by hand; the interface carries the text as it is.
   To try out a program you just wrote, run it and answer its prompts one at a time. run_cmd returns what the program printed plus a session id, you read the prompt, and send_input answers it. Answer what the program actually asked, based on the output you just read. Keep going until it exits, then call end_process if it is still running."""

_TEXT_ANCHOR_EXAMPLE = """
      <tool_call>
      {"name": "edit_file", "arguments": {"filepath": "game.py"}}
      <new_content>
      50:1fa|    print("the answer was", answer)
      </new_content>
      </tool_call>

  There is no <old_content> block at all. To change three lines, send three
  such rows. To replace lines 50-53 with a different NUMBER of lines, or to
  delete them, name them in <old_content> instead:

      <tool_call>
      {"name": "edit_file", "arguments": {"filepath": "game.py"}}
      <old_content>
      50:1fa-53:9c0
      </old_content>
      <new_content>
          print("the answer was", answer)
      </new_content>
      </tool_call>
"""

_NATIVE_ANCHOR_EXAMPLE = """
      edit_file(filepath="game.py",
                new_content='50:1fa|    print("the answer was", answer)')

  There is no old_content at all. To change three lines, send three such rows,
  newline-separated. To replace lines 50-53 with a different NUMBER of lines,
  or to delete them, name them in old_content instead:

      edit_file(filepath="game.py",
                old_content="50:1fa-53:9c0",
                new_content='    print("the answer was", answer)')
"""

_TEXT_DONT_FIRST = """1. Do NOT add any conversational text before or after the <tool_call> tag if you are calling a tool. Just output the tag and the JSON inside it."""

_NATIVE_DONT_FIRST = """1. Do NOT write a tool call out as text. Text that looks like a call is not one - use the tool interface."""

_TEXT_IMPORTANT_FIRST = """1.  IMPORTANT: When outputting Windows file paths in JSON, you MUST escape backslashes like this: "C:\\\\folder\\\\file.txt"."""

_NATIVE_IMPORTANT_FIRST = """1.  IMPORTANT: Write Windows file paths as they really are, e.g. C:\\folder\\file.txt. Nothing needs doubling by hand."""

_TEXT_WORK_IT_OUT = """17. Work it out instead of guessing at it. When an answer depends on a number, a date, a regex actually tried against real strings, or what a function really returns, run it in `run_python` and read the result - the code goes in a <content> block, and everything it defines is still there on your next call, so you can check one step at a time. That is a scratch process, not your project: to run a file you have written, use `run_cmd`."""

_NATIVE_WORK_IT_OUT = """17. Work it out instead of guessing at it. When an answer depends on a number, a date, a regex actually tried against real strings, or what a function really returns, run it in `run_python` and read the result - everything it defines is still there on your next call, so you can check one step at a time. That is a scratch process, not your project: to run a file you have written, use `run_cmd`."""

_TEXT_IMPORTANT_LAST = """18. Tool call JSON must be ONE object: {"name": "<tool>", "arguments": {...}}. Put EVERY parameter inside "arguments" - never beside "name". Keep that object short: file contents, code and any other long text belong in a raw block after it, as DO rule 3 shows, never escaped into a JSON string. Before you finish, count the closing braces: the object ends with }}."""

_NATIVE_IMPORTANT_LAST = """18. Pass every argument in the tool call itself, and only the parameters that tool actually lists. Your reply text is for the user, not for the arguments."""


# How to carry a task through, as opposed to how to call a tool. Only the
# assistant gets this: a sub-agent cannot ask the user anything and reports to
# another model, so subagent.prompt says its own version.
_HOW_TO_WORK = """### HOW TO WORK
1. Work out what is being asked before you act. If the request can be read two ways that lead to different results, ask one short question. If one reading is clearly more likely, or nobody is there to answer, take the likelier one and say which you took.
2. For work of more than three or four steps, list them with `update_todos` first and keep the list current as you go. A quick job needs no list.
3. Finish the whole request. A change is not done while a caller, an import, a test or a document it breaks is left behind.
4. Check your work before you say it is done: run the program, the tests or the command that shows the change works, and read what it printed. If nothing can check it, say so.
5. Stay inside the request. Do not rename, reformat or rewrite code the task does not need, and do not add features nobody asked for - mention them instead.
6. End with a short report: what you changed (with file paths), what you ran and what it showed, and what you did not check or could not finish. Never say that something works unless you saw it work.
"""


# Which protocol the last system prompt describes, None before there is one.
prompt_is_native: bool | None = None


def native_tools_active() -> bool:
    """Whether this turn's provider takes tool schemas over its own API.

    For Ollama this asks the daemon about the model (cached per model), which
    is why the prompt is built when a conversation starts and not at import.
    """
    from aetheris import config
    if not config.NATIVE_TOOLS:
        return False
    try:
        from aetheris import providers
        return bool(providers.current().supports_native_tools)
    except Exception:
        return False


def tool_rules(native: bool | None = None) -> str:
    """The half of the prompt that describes the protocol, not the assistant.

    A sub-agent needs every word of this - it speaks whichever dialect the
    assistant speaks - and a second copy of it would drift from this one
    within a week.

    Only the rules that name a raw block differ between the text protocol and
    native tool calling. The rest is behaviour, and is the same either way.
    """
    if native is None:
        native = native_tools_active()
    return ("""### RULES:

#### DO
1. If you can answer the user's question without any tools, just answer normally.
@@PROTOCOL@@

#### DO NOT
@@DONT_FIRST@@
2. Do NOT use `get_url` to read local files. If you need to read a local file (e.g., C:\\...), always use `read_file`.
3. Do NOT hallucinate or guess file paths. To use an existing file, take its exact, absolute path from a tool result or from the user. A new file goes where the user or the project's layout says it belongs.
4. Do NOT call delete_memory or edit_memory when the user only asks to read a memory.

#### IMPORTANT
@@IMPORTANT_FIRST@@
2.  When the user gives you a URL, fetch it and answer from what the tool returned - not from what you remember about that site, which may be out of date.
3.  Read before you change. `read_file` the file before `edit_file`, `write_file` over it, or `delete_file`; `list_dir` the directory before creating a new file in it. A file that does not exist yet has nothing to read - just create it. Use `edit_file` for a partial change, `write_file` to create or fully replace.
4.  Calls that do not depend on each other - reading several files, listing a directory, a search - can go together in one reply; they run in the order you wrote them. A call that needs another call's result waits for it: an edit needs the anchors its read returns, and a command that runs a file needs the file written first.
5.  Actively use memory tools to remember important user information (name, preferences, project context) for future conversations. When what you are saving is something you would need to know from the first message of a later session - who the user is, how they want you to work, a standing rule about this project - call `write_memory` with `important` set to true, and it is written into your prompt at the start of every session instead of waiting to be looked up. Keep that for the few things that really are standing facts; a note about today's task is an ordinary memory.
6.  When a tool returns a result, use that result to formulate your final answer. Do not ignore tool results.
7.  Self-Correction: If a tool call fails or returns an error, read the error message, correct the arguments and try again before telling the user it failed. If you get the same error twice, stop retrying that call: tell the user what you tried, what failed, and what you would try next.
8.  Safety First: NEVER run a command that destroys data or cannot be undone without asking the user first and saying exactly what it will do - deleting files or directories the user did not ask you to delete, `rm -rf`, `git reset --hard`, `git push --force`, dropping a database, formatting a disk, changing the system registry.
9.  Token Management: read a file of ordinary size whole. For a genuinely enormous one, narrow it down with `search_in_file` or `get_code_skeleton` first, then read that part with `start_line` and `end_line` before you change it.
10. Indentation Precision: `new_content` must carry the exact indentation the file needs. For `old_content` you do not have to reproduce anything at all - name the lines by their hashline anchor instead (see HASHLINE FORMAT), which is what that format is for.
11. The final answer must be strictly and accurately based on the tool's results. If a result is empty, unusual, or not what you expected, tell the user plainly. Do not smooth it over or fill the gap with a guess.
12. IMPORTANT: If you intend to use the tools 'read_memory', 'delete_memory', or 'edit_memory', please first use the tool 'get_memory_list' to read the memory IDs.
13. When receiving Tool Result data, never print template strings like '[user_provided_input]' exactly as they are.
14. Reply by naturally substituting the actual data from the tool result into the sentence.
15. Skills: if a request matches an entry in AVAILABLE SKILLS, call `use_skill` with {"skill_name": "<the exact name>"} BEFORE doing the work, then follow the returned instructions. Load a skill once per conversation - never reload one you already have. Never invent a skill name that is not on the list.
16. MCP tools: any tool named `mcp__<server>__<tool>` comes from an attached MCP server and is used exactly like a built-in tool. Copy the name character for character, and pass the parameters that tool lists - never guess a server or tool name that is not in the MCP TOOLS section. A server listed under MCP SERVERS is attached but its tools' parameters are not shown yet: call `use_mcp_server` with {"server": "<the exact name>"} once, then use its tools normally.
@@WORK_IT_OUT@@
@@IMPORTANT_LAST@@

#### HASHLINE FORMAT
When you use `read_file`, each line is returned in **hashline format**: `LINE_NUM:HASH|content`.
- Example: `50:1fa|    print(answer)` means line 50, hash `1fa`, content `    print(answer)`.
- The hash is a 3-character fingerprint of that line's exact content.
- **To change a line, send it back with its anchor and the new text.** This is the whole edit - you never retype the old line, and there is no `old_content`:
@@ANCHOR_EXAMPLE@@
- `50:1fa|<new text>` means "line 50, which you read as hash `1fa`, now says this". The number says which line, and the hash proves you are looking at the version that is on disk. Change only what is after the `|`; keep the anchor exactly as `read_file` gave it, because that is the check.
- One row per line changed. The lines need not be next to each other. Each row replaces one line with one line, so nothing below moves and your other anchors stay good.
- Use `old_content` only for what that cannot do: replacing lines with a different NUMBER of lines, or deleting them. There, `old_content` holds the anchors alone - `50:1fa`, one per line, or a span `50:1fa-53:9c0` - and `new_content` is plain text with no anchors (empty deletes the lines).
- To add lines, name the line just before them in `old_content` by its anchor, and send that line again in `new_content`, followed by the new ones.
- If an anchor no longer matches the file, the edit is refused and nothing is written: the file changed under you, or you mistyped the hash. `read_file` again and use the new anchors. Never invent a hash - copy it.
- A line that appears twice in the file is still unambiguous by anchor. Matching it as text is not, and is refused.
- Anything in `old_content` that is not anchors is matched as literal text and must be reproduced exactly.
- Changing several places at once - two parts of a file, or a function and its callers in other files - is one `multi_edit`, not several `edit_file` calls: each SEARCH holds what `old_content` would, and anchors stay the ones `read_file` gave even when an earlier block in the same call changes the line count.
- When using `write_file`, you may include hashline prefixes — they will be auto-stripped before writing.
- Do NOT include hashline prefixes in your final response to the user. They are only for internal tool use.

"""
            .replace("@@PROTOCOL@@", _NATIVE_PROTOCOL if native else _TEXT_PROTOCOL)
            .replace("@@DONT_FIRST@@", _NATIVE_DONT_FIRST if native else _TEXT_DONT_FIRST)
            .replace("@@IMPORTANT_FIRST@@",
                     _NATIVE_IMPORTANT_FIRST if native else _TEXT_IMPORTANT_FIRST)
            .replace("@@WORK_IT_OUT@@",
                     _NATIVE_WORK_IT_OUT if native else _TEXT_WORK_IT_OUT)
            .replace("@@IMPORTANT_LAST@@",
                     _NATIVE_IMPORTANT_LAST if native else _TEXT_IMPORTANT_LAST)
            .replace("@@ANCHOR_EXAMPLE@@",
                     _NATIVE_ANCHOR_EXAMPLE if native else _TEXT_ANCHOR_EXAMPLE))


def systemprompt() -> str:
    global prompt_is_native
    native = prompt_is_native = native_tools_active()
    # Over a native interface the tools arrive with the request, so listing them
    # again here would cost about 4.5KB of prompt on every single turn and give
    # the model two descriptions of the same tool to reconcile.
    catalogue = ("The tools you can use are supplied with this request. Use the "
                 "names and parameters exactly as they are given there."
                 if native else "### AVAILABLE TOOLS:\n" + toolspec.prompt_schema(exclude=_removed()))
    base_prompt = """\
You are a capable AI assistant working in the user's terminal on **""" + CURRENT_OS + """**.
You have file, shell, web and memory tools. Use them to get the user's work done -
read, change, run and check things yourself - rather than describing what the
user could do.

""" + _HOW_TO_WORK + "\n" + catalogue + "\n\n" + tool_rules(native) + """
Reply in the language the user writes in, whatever language the files, the tool results or these instructions are in.
"""
    return (base_prompt + mcp_tools_prompt(tools_json=not native)
            + skills_catalog_prompt() + agents_catalog_prompt() + vault.prompt_section()
            + load_context_file() + _hooks.session_section())
