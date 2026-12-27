import contextlib
import os
import sys
import re
import fnmatch
import json
import subprocess
import threading
import time
import shutil
import hashlib
import inspect
from collections import Counter
import requests
import psutil
from aetheris import atomic
from aetheris import config
from aetheris.config import S, TREE_SITTER_AVAILABLE, _TS_LANGUAGES, _EXT_TO_LANG
from aetheris.tui import (DrawnAbove, _fmt_tool_call, _approval_prompt,
                          ask_the_driver as _ask_the_driver)
from aetheris.skills import handle_use_skill
from aetheris import mcp_client
from aetheris import netguard
from aetheris import paths
from aetheris import channel
from aetheris import checkpoint
from aetheris import diagnostics
from aetheris import images
from aetheris import events
from aetheris import background as _background   # `background` is also an argument name here
from aetheris import git_ops
from aetheris import hooks
from aetheris import permissions
from aetheris import sandbox
from aetheris import shell_session
from aetheris import todos
from aetheris import toolspin
from aetheris import toolspec
from aetheris import vault
from aetheris import verify
from aetheris import sidebar
from aetheris import vm
from aetheris.websearch import search_web as search_pipeline, strip_html

if TREE_SITTER_AVAILABLE:
    from aetheris.config import Parser, Query, QueryCursor


def handle_search_web(query: str) -> str:
    # A query leaves the machine with nobody asked, like `get_url`'s address.
    # Nothing anybody searches for is this long; a file pasted into one is.
    query = str(query or "")
    if len(query) > config.SEARCH_QUERY_MAX_CHARS:
        return (f"{config.TOOL_ERROR_PREFIX} The search query is {len(query)} characters; "
                f"keep it under {config.SEARCH_QUERY_MAX_CHARS} - a few key terms, never "
                "file contents.")
    from aetheris import background
    return background.run_or_move("search_web", f"search: {query[:60]}",
                                  lambda cancel: search_pipeline(query), limit=None)


# Where a command's whole output goes when the model is shown only its end:
# made by the harness inside the session's scratch dir, so reading it back is
# not a read outside the project (`_read_outside`). Gone when the session ends.
_spilled = ""
SPILL_MAX_CHARS = 20_000_000    # shortcut: a longer output loses its start; raise if a log needs it


def _spill(text: str) -> str:
    """Save `text` whole for `read_file`. Its path, or "" if it could not be saved."""
    global _spilled
    try:
        if not _spilled:
            _spilled = os.path.join(sandbox.scratch(), "outputs")
            os.makedirs(_spilled, exist_ok=True)
        path = os.path.join(_spilled, f"output-{time.time_ns()}.txt")
        # newline="": the output keeps its own line endings - on Windows a
        # "\r\n" written in text mode came back as a blank line after each one.
        with open(path, "w", encoding="utf-8", errors="replace", newline="") as handle:
            handle.write(text[-SPILL_MAX_CHARS:])
        return path
    except OSError:
        return ""


def _trim_output(text: str) -> str:
    limit = config.CMD_OUTPUT_CHARS
    text = text.rstrip()
    if len(text) <= limit:
        return text
    path = "" if _background.PINNED.get() else _spill(text)
    if not path:
        return ("...[earlier output trimmed]\n" + text[-limit:])
    lines = text.count("\n") + 1
    return (f"...[earlier output trimmed: {len(text)} characters, {lines} lines in all. "
            f"Every line is saved in {path} - read_file it with start_line/end_line "
            f"rather than running the command again]\n"
            + text[-limit:])


def _session_result(session, output: str, ended: bool, timed_out: bool) -> str:
    """Turn one read from a live command into the text the model sees."""
    # A blind call's output stops here: `_blind_result` then reads the harness's
    # own words only, never something the command printed to look like them.
    output = "" if _background.PINNED.get() else _trim_output(output)

    if timed_out:
        session.close()
        return (f"[Error] '{session.command}' produced output for {config.CMD_TIMEOUT}s "
                "without stopping, so it was killed. Do not run it again unless you "
                "narrow it down."
                + (f"\n\n{output}" if output else ""))

    if ended:
        code = session.close()
        if code:
            note = sandbox.failure_hint(output) if getattr(session, "confined", False) else ""
            note = f"\n{note}" if note else ""
            return f"[Error] Command failed (exit code {code}).\n{output}{note}" if output \
                else f"[Error] Command failed (exit code {code})."
        return output or "(the command produced no output)"

    # Still running and gone quiet: from out here that is what a program sitting
    # at a prompt looks like.
    if _background.PINNED.get():
        session.close()             # blind: no session is left to read its output from
        return f"[Waiting] '{session.command}' stopped: it waited for input."
    shell_session.register(session)
    return (f"{output}\n\n"
            f"[Waiting] '{session.command}' is still running and has printed nothing for "
            f"{config.CMD_IDLE_TIMEOUT:g}s, so it is most likely waiting for input. "
            f"Read the output above and answer it with send_input:\n"
            f'    {{"name": "send_input", "arguments": {{"session": "{session.id}"}}}}\n'
            "    <stdin>\n    <your answer>\n    </stdin>\n"
            "Send an empty <stdin> block to just wait for more output, or call "
            f'end_process with session "{session.id}" to stop it.').strip()


# Set only by `run_user_cmd`, for the length of one command. Not a parameter of
# `safe_run_cmd`: that signature is the tool's, bound from what the model sent.
_keep_keys = False


def run_user_cmd(command: str) -> str:
    """`safe_run_cmd` for a command the person typed with `!`: environment intact."""
    global _keep_keys
    _keep_keys = True
    try:
        return safe_run_cmd(command)
    finally:
        _keep_keys = False


def _falsy(value) -> bool:
    """Whether a model's `sandbox` argument says no: false, "false", "no", "0", "off"."""
    return value is False or str(value).strip().lower() in ("false", "no", "0", "off")


def _ask_even_in_auto(label: str, details: list) -> bool:
    """`_approval_prompt` with auto mode and allow rules held back: the one
    question nothing may answer on the person's behalf. No "always allow" either."""
    from aetheris import tui
    saved = config.AUTO_ALLOW, config.POLICY_AUTO_ALLOW
    config.AUTO_ALLOW = config.POLICY_AUTO_ALLOW = False
    hidden = tui.CALLING.set(None)       # nor a PermissionRequest hook
    try:
        return bool(_approval_prompt(label, details))
    finally:
        tui.CALLING.reset(hidden)
        config.AUTO_ALLOW, config.POLICY_AUTO_ALLOW = saved


def safe_run_cmd(command_string: str, stdin_text: str = "", background="",
                 sandbox_flag="") -> str:
    """Run a shell command, and stay connected to it while it runs.

    The command is handed to the shell as written. It used to be split with
    `shlex` and then passed to `shell=True`, which mangled Windows paths (shlex
    eats backslashes) and left the shell to re-quote a list it had never been
    given - so `run_cmd` and what actually ran could differ.

    The process is not waited on to completion. Its output is drained as it
    appears, and when it goes quiet the output so far is returned along with the
    session id, so the model can read the prompt and answer it with `send_input`.
    That is the only way an interactive program can work here: its prompts are
    captured, so the user never sees them, and letting it hold the terminal just
    froze the app with nothing on screen.

    With `background` true it is not waited on at all: see `background.py`.
    """
    command = (command_string or "").strip()
    if not command:
        return "[Error] Empty command."

    stdin_text = stdin_text if isinstance(stdin_text, str) else ""
    # A blind call (`_background.PINNED`) runs here to the end: a job's output
    # can be read later, which is what blind exists to prevent.
    in_background = _truthy(background) and not _background.PINNED.get()

    details = [("command", command)]
    if in_background:
        details.append(("runs", "in the background - the conversation goes on"))
    if stdin_text.strip():
        # All of it: fed to a shell or an interpreter, it is what runs.
        details.append(("input", stdin_text.strip("\n")))
    # The person's own `!command` is never confined; the model's is, when the
    # sandbox is on, unless it asks out - and asking out always asks the person.
    leave = config.SANDBOX and not _keep_keys and _falsy(sandbox_flag)
    confined = config.SANDBOX and not _keep_keys and not leave
    if leave:
        details.append(("sandbox", "OFF - this command runs outside the sandbox: it can write "
                                   "anywhere and use the network"))
        if not _ask_even_in_auto("Run Command Outside The Sandbox", details):
            return "[System] User denied command execution."
    # A rule names the command alone, so none is offered for one that is fed more.
    elif not _approval_prompt("Run Command", details,
                              rule="" if stdin_text.strip() else f"run_cmd({command})"):
        return "[System] User denied command execution."

    from aetheris import providers      # here, not at the top: see `_handlers`
    if in_background:
        return _start_background(command, stdin_text,
                                 paths.command_environment() if _keep_keys
                                 else providers.child_environment(), confined)
    try:
        # The model's command runs without the provider keys in its
        # environment (`providers.child_environment`). A command the person
        # typed with `!` is theirs, and keeps their whole shell.
        session = shell_session.start(
            command, env=paths.command_environment() if _keep_keys else providers.child_environment(),
            confined=confined)
    except Exception as e:
        return f"[Error] Failed to execute command: {e}"

    if stdin_text.strip():
        session.send(stdin_text)

    from aetheris import background
    # The person's own `!command` is theirs to wait for, or stop with Ctrl+C.
    if _keep_keys or not background.movable():
        try:
            output, ended, timed_out = session.read_until_idle(
                config.CMD_IDLE_TIMEOUT, time.time() + config.CMD_TIMEOUT)
        except KeyboardInterrupt:
            session.close()
            return "[System] The command was cancelled by the user."
        return _session_result(session, output, ended, timed_out)

    # It may move to the background: the wait ends early at
    # AUTO_BACKGROUND_SECONDS, or on Ctrl+B (`background.MOVE`).
    hard = time.time() + config.CMD_TIMEOUT
    auto = float(config.AUTO_BACKGROUND_SECONDS or 0)
    with background.waiting():
        try:
            output, ended, timed_out = session.read_until_idle(
                config.CMD_IDLE_TIMEOUT, min(hard, time.time() + auto) if auto > 0 else hard,
                stop=background.MOVE)
        except KeyboardInterrupt:
            session.close()
            return "[System] The command was cancelled by the user."
        by_key = background.MOVE.is_set()
    if timed_out and (by_key or time.time() < hard) and background.room():
        try:
            job = background.hand_over(command, session, output)
            return background.moved_text("run_cmd", job.id, by_key, int(auto))
        except RuntimeError:
            pass
    if timed_out and time.time() < hard:
        # Not moved after all - no room: wait out the rest as before.
        try:
            more, ended, timed_out = session.read_until_idle(config.CMD_IDLE_TIMEOUT, hard)
        except KeyboardInterrupt:
            session.close()
            return "[System] The command was cancelled by the user."
        output += more
    return _session_result(session, output, ended, timed_out)


def handle_send_input(session_id: str, text: str) -> str:
    """Answer a running command's prompt and read what it says next."""
    shell_session.prune()
    session = shell_session.get(session_id)
    if session is None:
        running = shell_session.active()
        if not running:
            return ("[Error] No command is waiting for input. Start one with run_cmd "
                    "first - a command that has already finished cannot be resumed.")
        listing = ", ".join(f"'{s.id}' ({s.command})" for s in running)
        return f"[Error] No session '{session_id}'. Currently waiting: {listing}"

    text = text if isinstance(text, str) else str(text or "")
    details = [("session", f"{session.id}  ({session.command})"),
               ("input", text.strip().replace("\n", " ⏎ ") or "(nothing - just wait)")]
    if not _approval_prompt("Send Input", details, rule=f"send_input({session.command})"):
        return "[System] User denied sending input."

    if text.strip() and not session.send(text):
        code = session.close()
        return (f"[Error] '{session.command}' had already exited (code {code}), "
                "so the input went nowhere.")

    try:
        output, ended, timed_out = session.read_until_idle(
            config.CMD_IDLE_TIMEOUT, time.time() + config.CMD_TIMEOUT)
    except KeyboardInterrupt:
        session.close()
        return "[System] The command was cancelled by the user."

    return _session_result(session, output, ended, timed_out)


def _start_background(command: str, stdin_text: str, env, confined: bool = True) -> str:
    """`run_cmd` with `background`: started, and handed back as a job id."""
    from aetheris import background
    try:
        job = background.start(command, env=env, confined=confined)
    except RuntimeError as full:
        listing = ", ".join(f"{j.id} ({j.command})" for j in background.running())
        return (f"[Error] Not started: {full} ({listing}). Stop one with "
                f"end_process, or run this one without background.")
    except Exception as e:
        return f"[Error] Failed to start the command in the background: {e}"
    note = (" It gets no input, so the <stdin> you sent was not used."
            if stdin_text.strip() else "")
    return (f"[Success] Started in the background as job {job.id}: `{command}`.{note} "
            f"You will be told when it ends, with the end of its output. Meanwhile "
            f"read_background with job '{job.id}' shows what it has printed, and "
            f"end_process with session '{job.id}' stops it. Carry on with other work.")


def handle_read_background(job_id: str = "") -> str:
    """What a background job has printed since it was last read, and its state."""
    from aetheris import background
    if not str(job_id or "").strip():
        listed = background.jobs()
        if not listed:
            return "No background jobs. Start one with run_cmd and background=true."
        return "Background jobs:\n" + "\n".join(
            f"  {job.id}  {job.state()}  `{job.command}`" for job in listed)
    job = background.get(job_id)
    if job is None:
        known = ", ".join(j.id for j in background.jobs()) or "none"
        return f"[Error] No background job '{job_id}'. Jobs this session: {known}."
    fresh = job.unread(config.CMD_OUTPUT_CHARS).rstrip()
    head = f"Job {job.id} (`{job.command}`) is {job.state()}."
    if not job.running:
        # Said here too, so a job read after it ended is not announced again.
        job.reported = True
    if fresh:
        return f"{head} New output since the last read:\n{fresh}"
    return f"{head} Nothing new since the last read."


def handle_end_process(session_id: str) -> str:
    from aetheris import background
    job = background.get(session_id)
    if job is not None:
        was_running = job.running
        background.stop(job.id)
        if not was_running:
            return f"[Success] Job {job.id} (`{job.command}`) had already {job.state()}."
        return f"[Success] Stopped background job {job.id} (`{job.command}`)."
    session = shell_session.get(session_id)
    if session is None:
        return f"[Error] No running session '{session_id}'."
    command, sid = session.command, session.id
    session.close()
    return f"[Success] Stopped '{command}' (session {sid})."


# How much of the digest an anchor carries. Two characters is 256 values, and
# an anchor is checked against a *position* - so a line that has moved away and
# a different line that has moved in collide once in 256, and that collision is
# a silent overwrite of code the model never read. Three is 4096, for one more
# character per line: on this repository's largest file that is 465 tokens on a
# 23,600-token listing, 2%.
#
# The patterns below accept two *or* three, on purpose. A two-character digest
# can never equal a three-character hash, so it is refused either way - but
# being read as an anchor at all is what turns "old_content was not found" into
# "line 50 is not what 50:1f says it is; it now reads 50:1fa|...", which is the
# difference between a model that corrects itself and one that resends.
HASHLINE_DIGITS = 3

_HASHLINE_PATTERN = re.compile(r'^\d+:[0-9a-f]{2,3}\|')
# The same prefix with the line number lost: `1fa|print(answer)`.
_BARE_HASH = re.compile(r'^([0-9a-f]{3})\|')

def _existing_newline(filepath: str) -> str:
    """The line ending the file already uses, or "\\n" for one that is not there.

    Every read here goes through Python's universal newlines, so a CRLF file
    arrives as `\\n` and the information is gone by the time it is written back.
    `open(path, "w")` then translates to `os.linesep`, which on Windows turns a
    file with Unix endings into a file with Windows endings from top to bottom -
    a one-line edit that shows up in `git diff` as every line changed. Asking
    the file first is what keeps an edit to the size of the edit.
    """
    try:
        with open(filepath, "rb") as f:
            head = f.read(65536)
    except OSError:
        return "\n"
    # The ending most lines use: one CRLF line - a shebang saved on Windows -
    # used to turn every line of an LF file into CRLF on the next edit.
    crlf = head.count(b"\r\n")
    return "\r\n" if crlf and crlf * 2 >= head.count(b"\n") else "\n"


# What a file that is not UTF-8 is tried as, in order. CP949 because this is
# where Korean source and notes saved by older Windows editors end up - read as
# UTF-8 they were "Cannot read file" and nothing else. Decoded strictly, so a
# file that is neither is still refused rather than read as noise.
FALLBACK_ENCODINGS = ("cp949",)


def _read_text(filepath: str) -> tuple:
    """(text, encoding) for a text file, with newlines made `\\n` as `open` does.

    Raises `UnicodeDecodeError` - the UTF-8 one - when no encoding fits.
    """
    with open(filepath, "rb") as f:
        raw = f.read()
    try:
        text, encoding = raw.decode("utf-8"), "utf-8"
    except UnicodeDecodeError as not_utf8:
        for encoding in FALLBACK_ENCODINGS:
            try:
                text = raw.decode(encoding)
                break
            except UnicodeDecodeError:
                continue
        else:
            raise not_utf8
    return text.replace("\r\n", "\n").replace("\r", "\n"), encoding


def _existing_encoding(filepath: str) -> str:
    """The encoding a file already has, so writing it back keeps it.

    The same reason as `_existing_newline`: a one-line edit to a CP949 file
    that saved it as UTF-8 changed every Korean line in it, and the editor that
    made it showed the user mojibake.
    """
    try:
        return _read_text(filepath)[1]
    except (OSError, UnicodeDecodeError):
        return "utf-8"


def _would_erase_a_secret(filepath: str, text: str) -> list:
    """What `text` puts in a secret's place where the file holds the secret itself.

    Refused is a write that takes out a line holding a secret, in any form,
    puts in a line holding a placeholder or a `[hidden: ...]` label, and leaves
    fewer secrets than there were. So a `.env.example` full of placeholders is
    written without complaint, and so is a new line beside a secret that stays.
    """
    marks = [mark for mark in vault.stand_ins() if mark in text]
    if not marks:
        return []
    try:
        with open(filepath, "rb") as handle:
            existing = vault._decoded(handle.read()).replace("\r\n", "\n")
    except OSError:
        return []                   # a new file replaces nothing
    was, now = Counter(existing.split("\n")), Counter(text.replace("\r\n", "\n").split("\n"))
    added = "\n".join(now - was)
    if not vault.held("\n".join(was - now)) or vault.held(text) >= vault.held(existing):
        return []
    return [mark for mark in marks if mark in added]


def _keep_mixed_endings(filepath: str, text: str, newline: str, encoding: str):
    """`text` with each unchanged line keeping the ending it had, for a file
    that mixes CRLF and LF - else None, and one ending is used throughout.

    The file is edited with its endings made `\n`, so writing it back with
    one ending turned every line of a mixed file into a changed line.
    """
    try:
        with open(filepath, "r", encoding=encoding, newline="") as f:
            raw = f.read()
    except (OSError, UnicodeDecodeError, LookupError):
        return None
    if "\r\n" not in raw or not re.search(r"(?<!\r)\n", raw):
        return None
    import difflib
    old = raw.splitlines(keepends=True)
    new = text.replace("\r\n", "\n").splitlines(keepends=True)
    bare = lambda line: line.rstrip("\r\n")    # noqa: E731
    out = []
    for tag, i1, i2, j1, j2 in difflib.SequenceMatcher(
            None, [bare(x) for x in old], [bare(x) for x in new], autojunk=False).get_opcodes():
        if tag == "equal":
            for was, now in zip(old[i1:i2], new[j1:j2]):
                ending = was[len(bare(was)):] or newline
                out.append(bare(now) + (ending if now.endswith("\n") else ""))
        else:
            out += [bare(line) + (newline if line.endswith("\n") else "") for line in new[j1:j2]]
    return "".join(out)


def _write_file(filepath: str, text: str, newline: str = "\n",
                encoding: str = "utf-8") -> str:
    """Replace a file with `text`, all at once or not at all. "" or the problem.

    Through `atomic`, for the reason that module exists: `open(path, "w")`
    truncates first and writes second, so a crash, a full disk or a Ctrl-C in
    between leaves the user with half of their file - and every tool here is
    writing a file somebody has, not one it is creating from nothing.

    A missing parent directory stays an error rather than being created on the
    way past. `atomic.write_text` makes one because its own callers - settings,
    sessions, the agent board - own their directories; here the path came from
    a model, and quietly building `src/utils/helpers/` because it guessed at a
    layout is how a tree grows directories nobody asked for. `create_dir` is
    the tool for that, and it asks first.
    """
    directory = os.path.dirname(os.path.abspath(filepath))
    if not os.path.isdir(directory):
        return (f"[Error] Cannot write file: [Errno 2] No such file or directory: "
                f"{filepath!r} - {directory} does not exist. create_dir it first.")

    overwritten = _would_erase_a_secret(filepath, text)
    if overwritten:
        # A placeholder is never expanded into a file (vault.FILLED_IN), which
        # is what stops a secret being copied out through one. The other half
        # of that rule is here: writing the placeholder *over* the real value
        # would replace the key with the word `{{env:NAME}}` and lose it - and
        # the model, which cannot see either, would have no idea it had.
        return (f"[Error] Nothing was written. {filepath} currently holds the real "
                f"value behind {', '.join(overwritten)}, and this would put that "
                f"text there instead - which would destroy "
                f"{'it' if len(overwritten) == 1 else 'them'}. A secret is not "
                f"yours to rewrite: leave the line alone, or tell the user what "
                f"you would change and let them edit it.")
    if encoding != "utf-8":
        try:
            text.encode(encoding)
        except UnicodeEncodeError as e:
            # Saved as UTF-8 instead, every other line of the file would change
            # under the user; saved with `replace`, this line would.
            bad = text[e.start:e.end]
            return (f"[Error] Nothing was written. {os.path.basename(filepath)} is "
                    f"saved as {encoding}, which cannot hold {bad!r}. Write it "
                    f"without that character, or ask the user to convert the "
                    f"file to UTF-8 first.")
    if _batch is not None:
        # Inside `multi_edit`: every check above has passed, and the text is
        # kept for the batch to write once all of its edits have.
        _batch[_batch_key(filepath)] = text
        return ""
    kept = _keep_mixed_endings(filepath, text, newline, encoding)
    if kept is not None:
        text = kept
    elif newline != "\n":
        # A model that copied CRLF text sends `\r\n` itself; turned into
        # `\r\r\n` it would put a stray CR on every line.
        text = text.replace("\r\n", "\n").replace("\n", newline)
    try:
        atomic.write_text(filepath, text, encoding=encoding)
    except Exception as e:
        return f"[Error] Cannot write file: {e}"
    return ""


def _line_hash(line: str) -> str:
    return hashlib.md5(line.encode("utf-8")).hexdigest()[:HASHLINE_DIGITS]

def _copied_anchor(line: str):
    """The prefix match when `line` is a row copied out of a listing, else None.

    Proven by its hash: `21:373|` before text whose hash is `373`. Real text
    that merely looks like an anchor - `x = '3:abc|...'` - never hashes to it.
    """
    m = _HASHLINE_PATTERN.match(line)
    if m and line[:m.end() - 1].split(":", 1)[1] == _line_hash(line[m.end():]):
        return m
    return None


def _strip_bare_hashes(lines: list) -> list:
    """`lines` without `hhh|` prefixes, when they were copied from a listing.

    `200|OK` has the same shape, so the shape proves nothing: at least two
    rows, and half of those shaped like it, must hash to their own prefix. The
    others then lose theirs too - those are the rows the model changed.
    """
    rows = [(at, m) for at, line in enumerate(lines) if (m := _BARE_HASH.match(line))]
    proven = sum(_line_hash(lines[at][m.end():]) == m[1] for at, m in rows)
    if proven < 2 or proven * 2 < len(rows):
        return lines
    prefixed = {at: m.end() for at, m in rows}
    return [line[prefixed.get(at, 0):] for at, line in enumerate(lines)]


def _strip_hashlines(content: str, copied: bool = False) -> str:
    """`content` without the `N:hhh|` prefixes a listing put on its rows.

    All of them when nearly every row has one. With `copied`, for text that is
    written as it is, also any single row whose hash proves it was copied: a
    model that pasted one listed row among fresh ones wrote the anchor into
    the file otherwise - `21:373|    def from_pov(...)`, a SyntaxError.
    """
    lines = content.split("\n")
    if not lines:
        return content

    non_empty = [l for l in lines if l.strip()]
    if not non_empty:
        return content
    matched = sum(1 for l in non_empty if _HASHLINE_PATTERN.match(l))
    ratio = matched / len(non_empty)

    if ratio < 0.8:
        if not copied:
            return content
        return "\n".join(_strip_bare_hashes(
            [line[m.end():] if (m := _copied_anchor(line)) else line for line in lines]))

    stripped = []
    for line in lines:
        m = _HASHLINE_PATTERN.match(line)
        if m:
            stripped.append(line[m.end():])
        else:
            stripped.append(line)
    return "\n".join(stripped)


# ---------------------------------------------------------------------------
# run_python: the scratch VM (see vm.py for why it is not just `run_cmd python`)
# ---------------------------------------------------------------------------

_VM_NAMES_SHOWN = 12


def _trim_both_ends(text: str, limit: int) -> str:
    """Trim from the middle. The first lines and the last lines both matter.

    `_trim_output` keeps the tail, which is right for a command still printing.
    Here the whole run is over, and a loop that printed ten thousand lines is
    understood from how it started and how it ended - invariant 5.6b, applied
    to a tool result rather than to the context budget.
    """
    if len(text) <= limit:
        return text
    head = limit * 2 // 3
    tail = limit - head
    return (text[:head] + f"\n...[{len(text) - limit} characters trimmed]...\n"
            + text[-tail:])


def _truthy(value) -> bool:
    """`reset` arrives as a real boolean, or as the word for one.

    It has to be read carefully rather than with `bool()`: a model that sends
    `"reset": "false"` means the opposite of what the string is worth, and
    getting that wrong throws away every variable the model was working with.
    """
    if isinstance(value, str):
        return value.strip().lower() in ("true", "yes", "1", "on")
    return bool(value)


def _vm_footer(reply: dict) -> str:
    """What the model most needs to know afterwards: what it still has."""
    new_names = [name for name in (reply.get("new") or []) if name]
    if not new_names:
        return ""
    shown = ", ".join(new_names[:_VM_NAMES_SHOWN])
    if len(new_names) > _VM_NAMES_SHOWN:
        shown += f", and {len(new_names) - _VM_NAMES_SHOWN} more"
    return f"\n\n(kept for your next run_python call: {shown})"


_VM_FILES_SHOWN = 8


def _vm_files_note(reply: dict) -> str:
    """Where the files a call wrote are: not in the project.

    The code runs in the VM's scratch directory, and nothing in the call says
    so. A model that ran `open("report.csv", "w")` then told the person the
    report was in their project, or went looking for it there with read_file.
    """
    files = [name for name in (reply.get("files") or []) if name]
    if not files:
        return ""
    shown = ", ".join(files[:_VM_FILES_SHOWN])
    if len(files) > _VM_FILES_SHOWN:
        shown += f", and {len(files) - _VM_FILES_SHOWN} more"
    return (f"\n\n(written in the VM's scratch directory {vm.scratch_dir()}, NOT in the "
            f"project at {os.getcwd()}: {shown}. They are deleted when this session "
            f"ends. To put a file in the project, use write_file.)")


def _vm_missing_file_hint(error: str) -> str:
    """A relative path the code could not open was looked for in the scratch directory."""
    if "FileNotFoundError" not in error:
        return ""
    return (f"\nThe VM runs in its own scratch directory ({vm.scratch_dir()}), not in "
            f"the project. A project file needs its full path: the project is "
            f"{os.getcwd()}.")


def handle_run_python(content: str, stdin: str = "", reset: bool = False) -> str:
    """Run a snippet in the scratch VM and say what came back."""
    code = _strip_hashlines(content if isinstance(content, str) else "", copied=True)
    stdin_text = stdin if isinstance(stdin, str) else ""

    if not code.strip():
        return ("[Error] The call carried no code, so nothing was run. Send "
                "run_python again with the Python in a <content> block right "
                "after the JSON object.")

    # All of it: the approval is for the code that runs, not its first lines.
    details = [("code", code.strip()), ("in", vm.scratch_dir())]
    if stdin_text.strip():
        details.append(("input", stdin_text.replace("\n", " ⏎ ").strip()))
    if not _approval_prompt("Run Python", details, rule="run_python"):
        return "[System] User denied running the code."

    reply = vm.run(code, stdin_text, _truthy(reset))
    printed = _trim_both_ends(reply.get("output") or "", config.VM_OUTPUT_CHARS)

    # The VM was stopped, so the namespace is gone. Say that outright: a model
    # told only "it failed" goes on referring to a variable that no longer
    # exists, and the next error is a NameError that explains nothing.
    if reply.get("timeout"):
        return (f"[Error] The code was still running after {reply['timeout']:g}s, so the "
                "Python VM was stopped and restarted - every variable from earlier "
                "calls is gone. Look for a loop that never ends, or split the work up."
                + (f"\n\nIt printed this first:\n{printed}" if printed.strip() else ""))
    if reply.get("crashed"):
        detail = reply.get("detail") or ""
        return (f"[Error] {reply['crashed']}. It has been restarted, so every variable "
                "from earlier calls is gone."
                + (f"\n{detail}" if detail else "")
                + (f"\n\nIt printed this first:\n{printed}" if printed.strip() else ""))

    if reply.get("error"):
        head = f"It printed this before it failed:\n{printed}\n\n" if printed.strip() else ""
        return (f"[Error] {head}{reply['error']}{_vm_missing_file_hint(reply['error'])}"
                + _vm_files_note(reply))

    parts = [f"[Success] ran in {reply.get('seconds', 0.0):.2f}s."]
    if printed.strip():
        parts.append(printed.rstrip())
    if reply.get("value") is not None:
        parts.append(f"=> {reply['value']}")
    if len(parts) == 1 and not reply.get("new") and not reply.get("files"):
        parts.append("The code ran and produced nothing. To see a value, print() it "
                     "or end the snippet with the expression on its own line.")
    return "\n\n".join(parts) + _vm_footer(reply) + _vm_files_note(reply)




# ---------------------------------------------------------------------------
# editing by hashline anchor
# ---------------------------------------------------------------------------
#
# `read_file` returns every line as `50:1fa|print(answer)`, and until now that
# prefix was only a display aid: `edit_file` stripped it off and matched what
# was left as text. So the model still had to reproduce the line exactly - every
# space of indentation, every quote, every backslash - which is the single thing
# a small model gets wrong most often. And a line that appears twice anywhere in
# the file could not be edited at all: the snippet was ambiguous, and the edit
# was refused rather than guessed at.
#
# The prefix is enough on its own. `50` says which line to replace, and `1f`
# proves the model is looking at the version of it that is on disk right now.
# So an `old_content` made only of prefixes names its lines directly and the
# text is never retyped - and because a line number is unique, "found twice"
# stops being a possible answer.
#
# The hash is what makes this safe rather than merely convenient. A line number
# on its own would happily point at whatever has since moved into that position;
# with the hash, an edit against a stale reading of the file is refused and the
# model is told what is actually there now.

# `50:1fa`, or the whole row as read_file printed it: `50:1fa|print(answer)`.
_ANCHOR = re.compile(r'^\s*(\d+)\s*:\s*([0-9a-fA-F]{2,3})\s*(?:\|(.*))?$')
# A span, both ends verified: `50:1fa-53:9c0`.
_ANCHOR_SPAN = re.compile(r'^\s*(\d+)\s*:\s*([0-9a-fA-F]{2,3})\s*-\s*'
                          r'(\d+)\s*:\s*([0-9a-fA-F]{2,3})\s*$')

# The same span with the pipes still on it: `50:1fa-53:9c0|`, or
# `50:1fa|def f():-53:9c0|    return`. `read_file` prints a `|` after every
# anchor it produces, so a model writing a span puts one there too - it is
# generalising from the only example it has been shown. The strict pattern
# above is tried first and this one only when it misses, so what a correct
# span means does not change; this reads a spelling that used to fall through
# to text matching and come back as "old_content was not found", which says
# nothing about the anchor being one character off. Both ends are still
# hash-checked, and `_anchor_target` only takes a reading that *verifies*, so a
# row that splits in the wrong place loses to whichever reading describes the
# file. Non-greedy on the first text: split at the first `-<line>:<hash>`.
_ANCHOR_SPAN_PIPED = re.compile(r'^\s*(\d+)\s*:\s*([0-9a-fA-F]{2,3})\s*(?:\|.*?)?-\s*'
                                r'(\d+)\s*:\s*([0-9a-fA-F]{2,3})\s*(?:\|.*)?$')

# A row that names a line and quotes it but carries no hash: `3|    return x`
# or `3     return x`. Exactly one separator is consumed, so the line's own
# indentation survives into the text and can be compared with what is on disk.
# The quoted text is the whole of the evidence here - see `_anchor_problem`.
_ANCHOR_NO_HASH = re.compile(r'^[ \t]*(\d+)[ \t|](.*)$')


def _parse_anchors(old_content: str):
    """The lines an `old_content` *names*, or None if it quotes them instead.

    Returns `(first, last, checks, spanned)`. `checks` is the (line, hash, text)
    triples to verify - for a span only the two ends, since nobody can be asked
    to list every line between them.

    One ordinary line anywhere in the snippet makes the whole thing text: this
    has to be certain before it takes over, because falling through to the old
    behaviour is always safe and taking over wrongly is not.
    """
    rows = [row for row in (old_content or "").split("\n") if row.strip()]
    if not rows:
        return None

    def span_of(match):
        first, first_hash, last, last_hash = match.groups()
        return (int(first), int(last),
                [(int(first), first_hash.lower(), None),
                 (int(last), last_hash.lower(), None)], True)

    if len(rows) == 1:
        span = _ANCHOR_SPAN.match(rows[0])
        if span:
            return span_of(span)

    checks = []
    for row in rows:
        one = _ANCHOR.match(row)
        if not one:
            checks = None
            break
        number, digest, text = one.groups()
        checks.append((int(number), digest.lower(), text))
    if checks:
        return (checks[0][0], checks[-1][0], checks, False)

    return None


def _parse_piped_span(old_content: str):
    """A span still wearing the pipes `read_file` printed, or None.

    Kept apart from `_parse_anchors` because it is genuinely ambiguous with it:
    `6:cae|def f():-9:964|` reads as a span, and also as one anchor whose quoted
    text happens to contain `-9:964|`. Neither is silly, so this does not guess
    - `_anchor_target` tries both against the file and keeps whichever one
    describes it.
    """
    rows = [row for row in (old_content or "").split("\n") if row.strip()]
    if len(rows) != 1:
        return None
    span = _ANCHOR_SPAN_PIPED.match(rows[0])
    if not span:
        return None
    first, first_hash, last, last_hash = span.groups()
    return (int(first), int(last),
            [(int(first), first_hash.lower(), None),
             (int(last), last_hash.lower(), None)], True)


def _parse_unhashed_anchors(old_content: str):
    """Rows that name a line and quote it but carry no hash, or None.

    Same shape `_parse_anchors` returns, with `None` where the hash would be -
    which is what makes `_anchor_problem` insist on the quoted text for these
    rows. A line number on its own points at whatever has since moved into that
    position, and the quote is the only thing that says otherwise. `3 return x`
    is also what an ordinary snippet out of a numbered list looks like, so a
    reading that does not describe the file is not an error here: it goes back
    to being matched as text, exactly as it was before this existed.
    """
    rows = [row for row in (old_content or "").split("\n") if row.strip()]
    if not rows:
        return None
    checks = []
    for row in rows:
        one = _ANCHOR_NO_HASH.match(row)
        if not one:
            return None
        number, text = one.groups()
        checks.append((int(number), None, text))
    return (checks[0][0], checks[-1][0], checks, False)


def _show_lines(lines: list, numbers) -> str:
    """The lines named, in the shape `read_file` prints them.

    So a refusal hands back something that can be copied straight into the next
    call rather than costing a `read_file` round trip to go and look.
    """
    shown = []
    for number in sorted({n for n in numbers if 1 <= n <= len(lines)}):
        line = lines[number - 1]
        shown.append(f"  {number}:{_line_hash(line)}|{line[:160]}")
    return "\n".join(shown)


# The anchored row with the hash left off: `38|print()`. The pipe is required
# here - `38 print()` as *new* text is far more likely to be a line that really
# starts with a number than an anchor somebody forgot half of.
_PATCH_NO_HASH = re.compile(r'^[ \t]*(\d+)\|(.*)$')


def _no_old_content(filepath: str, file_content: str, new_content: str) -> str:
    """Nothing was named to replace. Say which of the two mistakes it was.

    A `new_content` of `38|print()` is the anchored row minus its hash, and the
    text after the `|` is what the line is to *become* - so there is nothing
    here that says the model ever read line 38, and nothing to check it against.
    It is refused rather than confirmed: the hash is what makes this form safe,
    and a model that is merely asked "are you sure?" says yes. But the refusal
    carries the lines it seems to have meant, in the shape read_file prints
    them, so the next call can be right without going back to look.

    Left alone otherwise, so a call that meant something else gets the same
    error it always did.
    """
    rows = [row for row in (new_content or "").split("\n") if row.strip()]
    matched = [_PATCH_NO_HASH.match(row) for row in rows]
    lines = file_content.split("\n")
    if rows and all(matched):
        numbers = [int(m.group(1)) for m in matched]
        listing = _show_lines(lines, numbers)
        # The example is built from a line that is actually in the file, not
        # from `numbers[0]`. A call naming `9999|x` and `2|y` produces a
        # listing - line 2 is real - and then indexing `lines[9998]` to build
        # the example raised IndexError out of the handler, so the model was
        # told "edit_file raised IndexError" instead of being shown the anchors
        # it was missing. `_show_lines` already sorts and filters to what
        # exists, so the first number it kept is the one to demonstrate with.
        shown = sorted(n for n in numbers if 1 <= n <= len(lines))
        if listing and shown:
            example = f"{shown[0]}:{_line_hash(lines[shown[0] - 1])}"
            return (f"[Error] Nothing was written. Those rows name lines but carry no "
                    f"hash, and the text after the `|` is what the line is to become - "
                    f"so there is nothing here that shows you have read what is "
                    f"already on {'them' if len(numbers) > 1 else 'it'}. "
                    f"{filepath} currently has:\n{listing}\n"
                    f"Send it again with each anchor exactly as it appears above - "
                    f"{example}|<the new line> - "
                    f"or read_file for the rest.")
    return ("[Error] old_content was empty, so nothing was named to replace. "
            "Either put the hashline anchors of the lines in old_content "
            "(e.g. 50:1fa), or put the anchor in front of each new line "
            "(50:1fa|<the new line>) and leave old_content out. To add lines, "
            "put the anchor of the line before them in old_content, and send "
            "that line again in new_content, followed by the new ones.")


def _quoted_wrong(file_content: str, old_content: str) -> str:
    """What the lines an unverified hash-less row named actually say, or "".

    Reached when `old_content` looked like `3 return x` and line 3 does not say
    that, so it was matched as text and the text was not there either. Both
    readings failed, and the model is told nothing about why - which is the loop
    a small model gets stuck in. This adds the half it cannot see.
    """
    unhashed = _parse_unhashed_anchors(old_content)
    if unhashed is None:
        return ""
    lines = file_content.split("\n")
    listing = _show_lines(lines, [number for number, _, _ in unhashed[2]])
    if not listing:
        return ""
    return (f"\nIf you meant to name lines by number, they need the hash too. "
            f"They currently read:\n{listing}")


def _anchor_target(filepath: str, file_content: str, old_content: str) -> tuple:
    """Resolve `old_content` to a span of lines.

    Three outcomes, and the caller needs to tell them apart:

        (None, None, "")       not anchors at all - match it as text, as before
        (None, None, <error>)  anchors, but they do not describe the file
        (start, end, "")       these lines, verified against what is on disk
    """
    lines = file_content.split("\n")

    # A row can be readable more than one way, and which one was meant is not
    # decidable from the row - `6:cae|def f():-9:964|` is both a span and one
    # anchor with an odd quoted text. So nothing here guesses: each reading is
    # checked against the file and the first that *describes* it wins. When
    # none does, the complaint is about the first reading, which is the one the
    # model most likely meant.
    readings = [reading for reading in (_parse_anchors(old_content),
                                        _parse_piped_span(old_content),
                                        _parse_unhashed_anchors(old_content))
                if reading is not None]
    if not readings:
        return None, None, ""

    problem = ""
    for index, reading in enumerate(readings):
        complaint = _anchor_problem(filepath, lines, reading)
        if not complaint:
            return reading[0], reading[1], ""
        if not index:
            problem = complaint

    # A hash-less row that does not describe the file is not an error: it is
    # ordinary text that happens to start with a number, and matching it as
    # text is what happened before this reading existed. Falling back is always
    # safe; taking over wrongly is not.
    if all(digest is None for _, _, checks, _ in readings for _, digest, _ in checks):
        return None, None, ""
    return None, None, problem


def _anchor_problem(filepath: str, lines: list, reading: tuple) -> str:
    """"" if this reading describes the file, else what is wrong with it."""
    first, last, checks, spanned = reading

    if last < first:
        return (f"[Error] The anchors run backwards: {first} comes after "
                f"{last}. Name the first line of the span first.")
    # `None` as the sentinel, not 0. Line 0 is one of the values this is
    # looking for, so a 0 default made the one case it could not report the one
    # case it read as "nothing wrong": `0:d41` fell straight through to the
    # hash check below, which compares against `lines[-1]`, and a hash that
    # happened to match handed `_edit_by_anchor` a start of 0. `lines[-1:0]` is
    # an empty slice, so the replacement was *inserted* near the end of the
    # file and reported as "line 0 replaced" - a write the model never asked
    # for, under a success message, which is exactly what invariant 5.12 is
    # there to make impossible.
    out_of_range = next((n for n, _, _ in checks if n < 1 or n > len(lines)), None)
    if out_of_range is not None:
        return (f"[Error] There is no line {out_of_range} in {filepath} - "
                f"it has {len(lines)} lines. read_file it again and take "
                f"the anchors from that listing.")
    if not spanned:
        numbers = [n for n, _, _ in checks]
        if numbers != list(range(first, last + 1)):
            return (f"[Error] The anchors {', '.join(str(n) for n in numbers)} are not one "
                    f"unbroken run of lines. Either list every line from {first} to {last}, "
                    f"or write the span as {first}:{checks[0][1]}-{last}:{checks[-1][1]}.")

    # When the row quotes the line, the quote decides; the hash decides only
    # when there is nothing else. The hash is a few hand-copied characters and
    # the line is not, so a line that reads exactly right is the stronger
    # evidence when they disagree - and, in the other direction, a hash that
    # agrees with a line the model quoted differently is not evidence at all.
    # Three characters collide once in 4096 and the file is edited over and
    # over, so that is not a hypothetical: the quoted line is what catches it.
    # Trailing whitespace is invisible and routinely dropped in copying;
    # leading whitespace is the indentation and has to match.
    for number, digest, text in checks:
        line = lines[number - 1]
        # `50:1fa|` quotes nothing, so it is `50:1fa`: the hash decides.
        if not (text or "").strip() and _line_hash(line) == digest:
            continue
        if text is not None:
            if text.rstrip() == line.rstrip():
                continue
            # A line carrying a secret was shown to the model with the value
            # replaced, so the redacted spelling is the *only* one it can quote
            # back. Without this the model quotes exactly what it was given,
            # is told the line "is not what you say it is", is shown the same
            # redacted line again, and has nowhere to go - the refusal loop
            # this file exists to avoid. The hash is still the real line's, so
            # the proof that it read the current file is untouched.
            if text.rstrip() == vault.redact(line).rstrip():
                continue
        return (f"[Error] Line {number} of {filepath} is not what "
                f"{number}{':' + digest if digest else ''}"
                f"{'|' + text[:80] if text is not None else ''} says it "
                f"is. It now reads {number}:{_line_hash(line)}|{line[:120]}\n"
                f"The file has changed since you read it, or the anchor was mistyped. "
                f"read_file it again and use the anchors from the new listing.")

    return ""


# The same row `read_file` printed, handed back with different text after the
# `|`: `38:ff7|print()` means "line 38, which currently hashes to ff, becomes
# print()". One row says which line, proves it is the line that was read, and
# carries the replacement - so the shortest possible edit is one line long and
# the old text is never repeated anywhere.
#
# Leading whitespace is allowed and dropped. `read_file` never indents a row, so
# an indented one is a model that reformatted the block - and writing its literal
# text into the file, which is what would otherwise happen, is a silent wrong
# edit. A real source line that looks like `50:1fa|...` is imaginable; one that
# still looks like it after this much of a coincidence is not.
_ANCHORED_LINE = re.compile(r'^\s*(\d+)\s*:\s*([0-9a-fA-F]{2,3})\|(.*)$')


def _parse_patch(new_content: str):
    """`new_content` read as rows that each replace the line they name, or None.

    Every row has to be one, blank rows included - a `new_content` that is only
    partly anchored is ordinary replacement text and is left alone.
    """
    rows = (new_content or "").split("\n")
    if not any(row.strip() for row in rows):
        return None
    patch = []
    for row in rows:
        matched = _ANCHORED_LINE.match(row)
        if not matched:
            return None
        number, digest, text = matched.groups()
        patch.append((int(number), digest.lower(), text))
    return patch


def _patch_disagrees(old_content: str, patch: list) -> str:
    """Whether an `old_content` was given that says something else.

    A patch already names its lines, so `old_content` has nothing left to add:
    empty is the expected case and the same anchors are accepted. Anything else
    is two different instructions in one call, and picking one of them silently
    is how the wrong line gets edited.
    """
    if not (old_content or "").strip():
        return ""
    parsed = _parse_anchors(old_content)
    if parsed is not None:
        first, last, checks, spanned = parsed
        named = list(range(first, last + 1)) if spanned else [n for n, _, _ in checks]
        if sorted(named) == sorted(number for number, _, _ in patch):
            return ""
    lines = ", ".join(str(number) for number, _, _ in patch)
    return (f"[Error] old_content and new_content do not name the same lines. When "
            f"each new line carries its own anchor, new_content already says "
            f"everything - it is replacing line(s) {lines}. Send it with old_content "
            f"empty, or with exactly those anchors in it.")


def _edit_by_patch(filepath: str, file_content: str, patch: list,
                   old_content: str) -> str:
    """Apply `38:ff7|print()` rows: each replaces the one line it names."""
    problem = _patch_disagrees(old_content, patch)
    if problem:
        return problem

    lines = file_content.split("\n")
    seen = set()
    for number, digest, _ in patch:
        if number in seen:
            return (f"[Error] Line {number} is given twice in new_content. A line can "
                    f"only become one thing. To replace one line with several, put "
                    f"the anchor in old_content and the new lines, unanchored, in "
                    f"new_content.")
        seen.add(number)
        if number < 1 or number > len(lines):
            return (f"[Error] There is no line {number} in {filepath} - it has "
                    f"{len(lines)} lines. read_file it again and take the anchors "
                    f"from that listing.")
        current = lines[number - 1]
        if _line_hash(current) != digest:
            # There is no second piece of evidence here: the text beside the
            # anchor is what the line is to become, not what it is now. So the
            # hash is the whole check, and it is not waived.
            return (f"[Error] Line {number} of {filepath} is not what {number}:{digest} "
                    f"says it is. It now reads {number}:{_line_hash(current)}|"
                    f"{current[:120]}\nWriting a new line over it would overwrite "
                    f"something you have not read. Nothing was written - read_file "
                    f"again and take the anchors from the new listing.")

    details = [("path", filepath)]
    for number, _, text in patch:
        lines[number - 1] = text
    text, partly = _approve_change("Edit File", filepath, file_content, "\n".join(lines),
                                   details, rule=f"edit_file({filepath})")
    if text is None:
        return partly or "[System] User denied file edit."
    problem = _write_file(filepath, text, _existing_newline(filepath),
                          _existing_encoding(filepath))
    if problem:
        return problem
    if partly:
        return f"[Success] File edited in part: {filepath}\n{partly}"

    which = ", ".join(str(number) for number, _, _ in patch)
    return (f"[Success] File edited: {filepath} (line{'s' if len(patch) > 1 else ''} "
            f"{which} replaced). One line became one line, so nothing below moved "
            f"and the rest of your anchors are still good."
            + _echo_region("\n".join(lines), [n for n, _, _ in patch], moved=False))


def _cut(text: str, limit: int) -> str:
    """`text` up to `limit`, saying how much is missing: a remote approver has
    only this text, and a diff that silently stops reads as the whole change."""
    if len(text) <= limit:
        return text
    return f"{text[:limit]}\n…[{len(text) - limit:,} more characters not shown]"


# Lines of context either side of a change, echoed back with the result.
EDIT_ECHO_LINES = 5
_EDIT_ECHO_MAX = 60          # ceiling, for an edit scattered across a big file


def _echo_region(file_content: str, changed: list, moved: bool) -> str:
    """The edited lines and their neighbours, as `read_file` would print them.

    Editing a line changes its hash, and changing the number of lines moves
    every anchor below it - so after an edit the model is holding anchors that
    are wrong, and its only recourse was to read the whole file again. That is
    a round trip and the whole file back into a context that is usually small,
    to recover a few lines it already knows.

    The lines it is working in are the ones it wants next, so they come back
    with the result: current, correct, and already in the format an edit is
    written in. Nothing is inferred here - this is the file as it now stands.
    """
    lines = file_content.split("\n")
    windows = []
    for number in sorted({n for n in changed if 1 <= n <= len(lines)}):
        low = max(1, number - EDIT_ECHO_LINES)
        high = min(len(lines), number + EDIT_ECHO_LINES)
        # Touching or overlapping windows become one, so a run of edits does
        # not print the same neighbourhood several times over.
        if windows and low <= windows[-1][1] + 1:
            windows[-1][1] = max(windows[-1][1], high)
        else:
            windows.append([low, high])
    if not windows:
        return ""

    shown, budget = [], _EDIT_ECHO_MAX
    for low, high in windows:
        if budget <= 0:
            shown.append("  …")
            break
        if shown:
            shown.append("  …")
        for number in range(low, min(high, low + budget - 1) + 1):
            shown.append(f"  {number}:{_line_hash(lines[number - 1])}|{lines[number - 1]}")
        budget -= high - low + 1

    return ("\nThe file now reads, around what you changed:\n" + "\n".join(shown)
            + ("\nAnchors outside this listing have moved with it; read_file for those."
               if moved else ""))


def _edit_by_anchor(filepath: str, file_content: str, start: int, end: int,
                    new_content: str) -> str:
    """Replace lines `start`..`end` outright. Every anchor has been verified."""
    lines = file_content.split("\n")
    count = end - start + 1
    where = f"line {start}" if count == 1 else f"lines {start}-{end} ({count} lines)"

    # An empty replacement removes the lines rather than leaving them blank,
    # which is the same thing `edit_file` has always done when asked to replace
    # a snippet with nothing.
    replacement = new_content.split("\n") if new_content else []

    details = [("path", filepath), ("replacing", where)]
    lines[start - 1:end] = replacement
    text, partly = _approve_change("Edit File", filepath, file_content, "\n".join(lines),
                                   details, rule=f"edit_file({filepath})")
    if text is None:
        return partly or "[System] User denied file edit."
    problem = _write_file(filepath, text, _existing_newline(filepath),
                          _existing_encoding(filepath))
    if problem:
        return problem
    if partly:
        return f"[Success] File edited in part: {filepath}\n{partly}"

    shifted = len(replacement) != count
    note = (" Every line below it has moved." if shifted else "")
    # The lines that are now where the edit landed, so the next edit in this
    # neighbourhood needs no read_file. A deletion leaves nothing of its own to
    # show, so the window is taken around where the lines used to start.
    touched = (list(range(start, start + len(replacement))) if replacement
               else [min(start, max(1, len(lines)))])
    return (f"[Success] File edited: {filepath} ({where} replaced).{note}"
            + _echo_region("\n".join(lines), touched, moved=shifted))


# A path and a body are the two arguments every file tool takes, and a small
# model sends the wrong *type* for them often enough to be worth naming: a path
# as `{"path": "x"}` because it read the schema as nesting, a body as a list of
# lines because it was thinking in lines. Both used to raise out of the handler
# on the first `.split` or `.strip`.
#
# A body is joined, because a list of lines is unambiguous and refusing it would
# throw away a write the model got right in every other respect. A path is not:
# there is no one thing `{"path": "x"}` can safely mean, so it is refused with
# the shape that was wanted.

def _unmention(value: str) -> str:
    """`value` without the `@` a model copied from an @-mention, if that finds the file.

    Only when it does: `@types/x` is a real path too.
    """
    if value.startswith("@") and not os.path.exists(value):
        bare = value[1:]
        if len(bare) > 1 and bare[0] == bare[-1] and bare[0] in "\"'":
            bare = bare[1:-1]
        if os.path.exists(bare):
            return bare
    return value


# The arguments that name a file. Read here, at the door, so the permission
# rules, the checkpoint and the AI commit see the path the handler will use:
# a deny rule for `.env` must not be stepped round by spelling it `@.env`.
_PATH_ARGUMENTS = ("filepath", "file_path", "src", "dst", "dirpath", "path")


def _arguments_read(function_name: str, arguments: dict) -> dict:
    """A built-in tool's arguments as it will read them; any other tool's as sent."""
    tool = toolspec.get(function_name)
    return tool.canonical(arguments) if tool is not None else arguments


def _settle_paths(function_name: str, arguments: dict) -> dict:
    """`arguments` with every path as the handler will use it, before anything judges it.

    The handlers drop the spaces around a path and an `@` copied from a mention,
    and a copy into a folder writes a file inside it. Judged as it was sent, a
    path one space away from the real one passed every guard: outside the
    project, a file the harness protects, what /undo has to keep.
    """
    ours = toolspec.get(function_name) is not None      # an MCP tool reads its own spaces
    settled = {key: _unmention(arguments[key].strip()) for key in _PATH_ARGUMENTS
               if isinstance(arguments.get(key), str)
               and (ours or arguments[key].strip().startswith("@"))}
    if function_name == "copy_file" and settled.get("src") and settled.get("dst") \
            and os.path.isdir(settled["dst"]):
        settled["dst"] = os.path.join(settled["dst"], os.path.basename(settled["src"]))
    return {**arguments, **settled}


def _as_path(value, name: str = "filepath") -> tuple:
    """(path, complaint). The path as a string, or why it cannot be one."""
    if isinstance(value, str):
        value = _unmention(value.strip())
        if value:
            return value, ""
        # Empty, as when the model put the path under another key: refused
        # here, before an approval prompt asks about writing to no file.
        value = ""
    if value is None or value == "" or value == {} or value == []:
        return "", (f"[Error] No '{name}' was given. Send it inside \"arguments\" "
                    "in the tool call JSON, as a plain string.")
    return "", (f"[Error] '{name}' must be a plain string path, not "
                f"{type(value).__name__}. You sent {json.dumps(value, ensure_ascii=False, default=str)[:120]}. "
                f'Send it as "{name}": "path/to/file".')


def _outside_workspace(path: str) -> bool:
    """Whether `path` - followed through any symlink - is outside the working
    directory and every directory `/add-dir` added (`config.ADDED_DIRS`)."""
    try:
        resolved = os.path.normcase(os.path.realpath(path))
    except (OSError, ValueError):
        return True
    roots = [os.getcwd()] + [d for d in config.ADDED_DIRS if isinstance(d, str)]
    for root in roots:
        try:
            root = os.path.normcase(os.path.realpath(root))
            if os.path.commonpath([resolved, root]) == root:
                return False
        except (OSError, ValueError):  # another drive on Windows, or no cwd
            continue
    return True


def _is_spilled(path: str) -> bool:
    """A file `_spill` saved: the harness's own copy of output already shown."""
    if not _spilled:
        return False
    try:
        return os.path.dirname(os.path.realpath(path)) == os.path.realpath(_spilled)
    except (OSError, ValueError):
        return False


def _read_outside(tool: str, path: str) -> str:
    """"" when `tool` may read `path`, otherwise the refusal.

    Inside the project a read asks nobody. Outside it - `~/.ssh`, another
    project, the rest of the home directory - it is asked about first: what a
    model reads goes to the provider, and a page it fetched may have told it
    what to go and read. An allow rule (`read_file(/some/dir/*)`) or `/automode`
    waves it through as for any other approval.
    """
    if not _outside_workspace(path) or _is_spilled(path):
        return ""
    absolute = os.path.abspath(path)
    if _approval_prompt("Read Outside The Project",
                        [("tool", tool), ("path", absolute)],
                        rule=f"{tool}({absolute})"):
        return ""
    return (f"[System] User denied {tool} outside the project folder: {absolute}. "
            "Work with the files in the project, or ask the user for what you need.")


def _as_text(value) -> str:
    """A body as text, allowing for the model that sent it a line at a time."""
    if isinstance(value, str):
        return value
    if isinstance(value, (list, tuple)):
        return "\n".join(_as_text(item) for item in value)
    if value is None:
        return ""
    return str(value)


def _same_name_hint(filepath: str) -> str:
    """Where in the project a file of this name is, for a path that was guessed.

    A small model asked for "a config.ini somewhere under here" reads
    `here/config.ini`, is told only "No such file", and answers that there is
    none: gemma4:e4b did so 5 times in 5 (bench `find_nested`).
    """
    name = os.path.basename(filepath)
    try:
        found = [n.replace(os.sep, "/") for n in _workspace_files(os.getcwd())
                 if os.path.basename(n) == name]
    except Exception:
        return ""
    if not found:
        return ""
    more = f" (and {len(found) - 5} more - find_files lists them)" if len(found) > 5 else ""
    return (f"\n[Hint] A file named {name} is in the project at: "
            f"{', '.join(found[:5])}{more}. find_files finds files by name.")


def handle_read_file(filepath: str, start_line=0, end_line=0, limit=0) -> str:
    filepath, complaint = _as_path(filepath)
    if complaint:
        return complaint
    refused = _read_outside("read_file", filepath)
    if refused:
        return refused
    if images.is_image(filepath):
        # Read as text a PNG is a screenful of broken bytes that says nothing
        # and costs a thousand tokens to say it. A small model reaches for
        # `read_file` for everything, so it is sent to the right tool here
        # rather than left to work out what it is looking at.
        return (f"{config.TOOL_ERROR_PREFIX} {os.path.basename(filepath)} is an "
                f"image ({images.describe(filepath)}), not text. Call "
                "`view_image` with this path to look at it.")
    try:
        start, end, count = int(start_line or 0), int(end_line or 0), int(limit or 0)
    except (TypeError, ValueError):
        return (f"{config.TOOL_ERROR_PREFIX} start_line and end_line are line "
                "numbers, counting from 1.")
    if count > 0 and end <= 0:
        # `offset` + `limit`: so many lines from there. Ignored, it read to the
        # end of a file that was asked for in part because it is too big.
        end = max(1, start) + count - 1
    try:
        content, encoding = _read_text(filepath)
    except FileNotFoundError as e:
        return f"[Error] Cannot read file: {e}" + _same_name_hint(filepath)
    except Exception as e:
        return f"[Error] Cannot read file: {e}"
    lines = content.split("\n")
    total = len(lines)
    first = max(1, start)
    last = min(total, end) if end > 0 else total
    if first > total:
        return (f"{config.TOOL_ERROR_PREFIX} {os.path.basename(filepath)} has "
                f"{total} lines, so start_line {first} is past the end.")
    if last < first:
        return (f"{config.TOOL_ERROR_PREFIX} end_line {end} comes before "
                f"start_line {first}.")
    rows = [f"{n}:{_line_hash(line)}|{line}"
            for n, line in enumerate(lines[first - 1:last], first)]
    shown = len(rows)
    if not config.RETURN_ALL_FILE_CONTENT:
        # Cut between lines, never inside one: half a line carries the hash of
        # the half, and an edit anchored to it is refused for a reason the
        # model cannot see.
        size = 0
        for shown, row in enumerate(rows, 1):
            size += len(row) + 1
            if size > config.FILE_MAX_DISPLAY_LENGTH and shown > 1:
                shown -= 1
                break
    body = "\n".join(rows[:shown])
    # Said, because an edit that brings in a character the file's encoding
    # cannot hold is refused, and the model should know that beforehand.
    said = ("" if encoding == "utf-8" else
            f"\n[This file is {encoding}, not UTF-8. Edits keep it {encoding}.]")
    reached = first + shown - 1
    if reached < last:
        return (body + f"\n...[Too long - stopped at line {reached} of {total}. "
                f"read_file with start_line={reached + 1} reads on.]..." + said)
    if first > 1 or last < total:
        return body + f"\n[lines {first}-{last} of {total}]" + said
    return body + said

def handle_view_image(filepath: str) -> str:
    """Put an image in front of the model on its next request.

    A tool result is a string, so this cannot hand a picture back the way
    `read_file` hands back text. It checks the file and leaves the path with
    `images`, and `llm_client` hangs it on the tool-result message it is about
    to append - which is the message the model reads next.
    """
    filepath, complaint = _as_path(filepath)
    if complaint:
        return complaint
    refused = _read_outside("view_image", filepath)
    if refused:
        return refused
    if not os.path.exists(filepath):
        return f"{config.TOOL_ERROR_PREFIX} No such file: {filepath}"
    if not images.is_image(filepath):
        return (f"{config.TOOL_ERROR_PREFIX} {os.path.basename(filepath)} is not "
                f"an image this harness can send. It handles "
                f"{', '.join(sorted(set(images.MEDIA_TYPES.values())))}. "
                "Use `read_file` for text.")
    from aetheris import providers      # here, not at the top: see `_handlers`
    provider = providers.current()
    if not provider.sees_images():
        return (f"{config.TOOL_ERROR_PREFIX} {provider.model or provider.label} "
                "cannot see images, so there is no point sending one. Answer "
                "from what you can read, or ask the user to switch models.")
    data, _kind, why = images.encode(filepath)
    if not data:
        return f"{config.TOOL_ERROR_PREFIX} {why}"
    images.want(filepath)
    note = f" ({why})" if why else ""
    return (f"[Image attached: {filepath}]{note}\nIt is in front of you with "
            "this result - look at it and answer. Do not call view_image for "
            "the same file again.")


def handle_write_file(filepath: str, content: str) -> str:
    filepath, complaint = _as_path(filepath)
    if complaint:
        return complaint

    content = _strip_hashlines(_as_text(content), copied=True)

    # A write with no body over an existing file is a malformed call - the body
    # went missing between the model and here. Saying so lets the model resend
    # it; writing it out would quietly destroy the file. A new file may be
    # empty (`__init__.py`, `.gitkeep`), and the result says it is.
    existing = os.path.isfile(filepath) and os.path.getsize(filepath) > 0
    if not content.strip() and existing:
        return ("[Error] The call carried no content, so nothing was written"
                f"{' (the existing ' + filepath + ' was left untouched)' if existing else ''}. "
                "Send write_file again with the file body in a <content> block right "
                "after the JSON object.")

    try:
        before = _read_text(filepath)[0] if os.path.isfile(filepath) else ""
    except Exception:
        before = ""
    content, partly = _approve_change("Write File", filepath, before, content,
                                      [("path", filepath)],
                                      rule=f"write_file({filepath})")
    if content is None:
        return partly or "[System] User denied file write."
    problem = _write_file(filepath, content, _existing_newline(filepath),
                          _existing_encoding(filepath))
    if problem:
        return problem
    if partly:
        return f"[Success] File written in part: {filepath}\n{partly}"
    if not content:
        return f"[Success] Empty file written: {filepath}"
    return f"[Success] File written: {filepath}"

def handle_edit_file(filepath: str, old_content: str, new_content: str) -> str:
    """Replace part of a file. Three ways of saying which part, in this order.

    1. `new_content` rows that each carry their own anchor - `38:ff7|print()` -
       replace the line each one names, and `old_content` is not needed at all.
       The shortest form there is, and the one that never repeats the old text.
    2. `old_content` made of anchors - `50:1fa`, the whole row
       `50:1fa|print(answer)`, several rows, or a span `50:1fa-53:9c0` - names the
       lines, and `new_content` is what replaces them. This is the form to use
       when the number of lines changes, or when they are to be deleted.
    3. Anything else in `old_content` is matched as literal text, exactly as it
       always was.
    """
    filepath, complaint = _as_path(filepath)
    if complaint:
        return complaint
    # The file is read with its line endings made `\n`, so `\r\n` copied from a
    # CRLF file could never match and was reported as text that is not there.
    old_content = _as_text(old_content).replace("\r\n", "\n")
    new_content = _as_text(new_content).replace("\r\n", "\n")

    try:
        file_content = (_batch[_batch_key(filepath)]
                        if _batch is not None and _batch_key(filepath) in _batch
                        else _read_text(filepath)[0])
    except Exception as e:
        return f"[Error] Cannot read file: {e}"

    # Before `_strip_hashlines`, which would eat the very anchors this reads.
    patch = _parse_patch(new_content)
    if patch is not None:
        return _edit_by_patch(filepath, file_content, patch, old_content)

    if not (old_content or "").strip():
        return _no_old_content(filepath, file_content, new_content)

    raw_old = old_content
    new_content = _strip_hashlines(new_content, copied=True)

    start, end, problem = _anchor_target(filepath, file_content, old_content)
    if problem:
        return problem
    if start is not None:
        return _edit_by_anchor(filepath, file_content, start, end, new_content)

    old_content = _strip_hashlines(old_content)
    if old_content not in file_content:
        return ("[Error] The specified old_content was not found in the file. If the "
                "exact text is hard to reproduce, read_file the file and put the "
                "line's hashline anchor (e.g. 50:1fa) in old_content instead."
                + _quoted_wrong(file_content, raw_old))
    count = file_content.count(old_content)
    if count > 1:
        return (f"[Error] old_content found {count} times. Give a longer snippet, or "
                f"put the line's hashline anchor (e.g. 50:1fa, from read_file) in "
                f"old_content instead - a line number is never ambiguous.")

    new_file_content = file_content.replace(old_content, new_content, 1)
    text, partly = _approve_change(
        "Edit File", filepath, file_content, new_file_content,
        [("path", filepath)],
        rule=f"edit_file({filepath})")
    if text is None:
        return partly or "[System] User denied file edit."
    problem = _write_file(filepath, text, _existing_newline(filepath),
                          _existing_encoding(filepath))
    if problem:
        return problem
    if partly:
        return f"[Success] File edited in part: {filepath}\n{partly}"

    # A text match names no lines, so where it landed is worked out from
    # how much of the file came before it.
    at = file_content.index(old_content)
    first = file_content.count("\n", 0, at) + 1
    touched = list(range(first, first + max(1, new_content.count("\n") + 1)))
    shifted = new_content.count("\n") != old_content.count("\n")
    return (f"[Success] File edited: {filepath}"
            + _echo_region(new_file_content, touched, moved=shifted))

# ---------------------------------------------------------------------------
# multi_edit: several changes, to one file or several, as one
# ---------------------------------------------------------------------------
#
# `edit_file` changes one place in one file. A change that touches a function
# and its three callers took four calls, four approvals and four commits, and
# when the third was refused the first two stayed - half a rename. Here every
# change is checked first and none is written unless all of them can be; then
# one approval, one write per file, one commit, one /undo.
#
# Each change is made by `handle_edit_file` itself, so every form it accepts
# and every check it makes - anchors verified against the file, a quoted
# snippet that must occur exactly once - is the same here. `_batch` holds the
# files as they would become, so the edits run against those, and nothing
# reaches the disk until the end.

_batch = None                    # {path key: text} while a multi_edit is staging


def _batch_key(filepath: str) -> str:
    return os.path.normcase(os.path.abspath(filepath))


# ---------------------------------------------------------------------------
# A diff at the approval prompt, and keeping only some of its hunks
# ---------------------------------------------------------------------------

DIFF_SHOWN_LINES = 80


def _hunks(before: str, after: str) -> list:
    """The change as hunks: lists of difflib opcodes, one line of context each."""
    import difflib
    matcher = difflib.SequenceMatcher(None, before.split("\n"), after.split("\n"),
                                      autojunk=False)
    return [group for group in matcher.get_grouped_opcodes(1)
            if any(tag != "equal" for tag, *_ in group)]


_WORDS = re.compile(r"\w+|\s+|[^\w\s]")


def _changed_words(old: str, new: str) -> tuple:
    """`old` and `new` with the characters that differ marked, or None.

    Only for a line that was edited rather than replaced: past a point the
    marks cover most of the row and say nothing the row colour does not.
    """
    import difflib
    # By word, not by character: a character diff marks the stray letters two
    # different words happen to share, and reads as noise.
    a, b = _WORDS.findall(old), _WORDS.findall(new)
    matcher = difflib.SequenceMatcher(None, a, b, autojunk=False)
    if matcher.ratio() < 0.5:
        return None
    marked_old, marked_new = [], []
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag == "equal":
            marked_old.append("".join(a[i1:i2]))
            marked_new.append("".join(b[j1:j2]))
            continue
        if i2 > i1:
            marked_old.append(f"{S.DEL_WORD}{''.join(a[i1:i2])}{S.DEL_BG}")
        if j2 > j1:
            marked_new.append(f"{S.ADD_WORD}{''.join(b[j1:j2])}{S.ADD_BG}")
    return "".join(marked_old), "".join(marked_new)


def _diff_row(number, sign: str, text: str, digits: int, bg: str, width: int) -> list:
    """One line of a diff as rows: its number, its sign, its text, its colour.

    `width` 0 is for text that is not drawn - the hunk a remote is asked about,
    the note to the model - and gets no colour and no padding.
    """
    gutter = f"{'' if number is None else number:>{digits}} {sign} "
    if not width:
        return [f"{gutter}{config._TERMINAL_CODES.sub('', text)}".rstrip()]
    room = max(8, width - len(gutter))
    rows = []
    for index, row in enumerate(config.wrap_cells(text.expandtabs(4), room) or [""]):
        used = sum(config.cell_width(c) for c in config._TERMINAL_CODES.sub("", row))
        lead = gutter if index == 0 else " " * len(gutter)
        if bg:
            mark = S.DEL_WORD if sign == "-" else S.ADD_WORD
            rows.append(f"  {mark}{lead}{bg}{row}{bg}{' ' * max(0, room - used)}{S.R}")
        else:
            rows.append(f"  {S.MUTED}{lead}{S.R}{row}")
    return rows


def _hunk_lines(before: list, after: list, group: list, width: int = 0) -> list:
    """One hunk as diff rows: drawn when `width` is given, plain text otherwise."""
    digits = len(str(max(len(before), len(after), 1)))
    rows = []
    for tag, i1, i2, j1, j2 in group:
        if tag == "equal":
            for at in range(i1, i2):
                if at == len(before) - 1 and not before[at]:
                    continue      # the "line" after a final newline: nothing there
                rows += _diff_row(j1 + at - i1 + 1, " ", before[at], digits, "", width)
            continue
        old, new = list(before[i1:i2]), list(after[j1:j2])
        if tag == "replace" and width:
            for k in range(min(len(old), len(new))):
                marked = _changed_words(old[k], new[k])
                if marked:
                    old[k], new[k] = marked
        for at, line in enumerate(old):
            rows += _diff_row(i1 + at + 1, "-", line, digits, S.DEL_BG, width)
        for at, line in enumerate(new):
            rows += _diff_row(j1 + at + 1, "+", line, digits, S.ADD_BG, width)
    return rows


def _diff_counts(before: str, after: str, hunks: list) -> str:
    """"3 additions and 1 removal" - or, for a new file, how long it is."""
    if not before:
        lines = after.count("\n") + (0 if after.endswith("\n") or not after else 1)
        return f"{lines} line{'s' if lines != 1 else ''}"
    added = sum(j2 - j1 for group in hunks for tag, _, _, j1, j2 in group if tag != "equal")
    removed = sum(i2 - i1 for group in hunks for tag, i1, i2, _, _ in group if tag != "equal")
    parts = []
    if added:
        parts.append(f"{added} addition{'s' if added != 1 else ''}")
    if removed:
        parts.append(f"{removed} removal{'s' if removed != 1 else ''}")
    return " and ".join(parts) or "no change"


def _shown(text: str) -> list:
    """`text` as the lines a person is shown: secrets hidden, controls visible.

    The diff prints a file's content before it is written, often a `.env`; the
    approval box hides secrets (`vault.redact`) and so must this. Redacted whole
    so the secrets are looked up once, and line by line only when a value held a
    newline and the lines no longer match the hunks they are drawn from.
    """
    from aetheris import vault
    lines = text.split("\n")
    hidden = vault.redact(text).split("\n")
    if len(hidden) != len(lines):
        hidden = [vault.redact(line) for line in lines]
    return [config.visible(line) for line in hidden]


def _show_diff(filepath: str, before: str, after: str, hunks: list) -> None:
    """The change as it will land: what, how much, and each hunk in colour."""
    a, b = _shown(before), _shown(after)
    what = "Writing" if not before else "Updating"
    print(f"  {S.MUTED}⎿{S.R}  {what} {S.BOLD}{config.visible(filepath)}{S.R} with "
          f"{_diff_counts(before, after, hunks)}")
    width = max(40, config.tw() - 4)
    shown = 0
    for number, group in enumerate(hunks, 1):
        rows = _hunk_lines(a, b, group, width)
        if shown and shown + len(rows) > DIFF_SHOWN_LINES:
            print(f"  {S.MUTED}… {len(hunks) - number + 1} more hunk"
                  f"{'s' if len(hunks) - number else ''} not shown{S.R}")
            return
        if number > 1:
            print(f"  {S.MUTED}⋮{S.R}")
        if len(rows) > DIFF_SHOWN_LINES:
            print("\n".join(rows[:DIFF_SHOWN_LINES]))
            print(f"  {S.MUTED}… {len(rows) - DIFF_SHOWN_LINES} more lines{S.R}")
            return
        print("\n".join(rows))
        shown += len(rows)


_HUNK_HEAD = re.compile(r"^@@ -(\d+)(?:,\d+)? \+(\d+)(?:,\d+)? @@")


def _patch_changes(before: list, after: list, digits: int, width: int) -> list:
    """A run of removed lines then added lines, drawn as `_hunk_lines` draws one."""
    rows = []
    old = [text for _, text in before]
    new = [text for _, text in after]
    for k in range(min(len(old), len(new))):
        marked = _changed_words(old[k], new[k])
        if marked:
            old[k], new[k] = marked
    for (number, _), text in zip(before, old):
        rows += _diff_row(number, "-", text, digits, S.DEL_BG, width)
    for (number, _), text in zip(after, new):
        rows += _diff_row(number, "+", text, digits, S.ADD_BG, width)
    return rows


def _show_patch(patch: str) -> None:
    """A git patch (`/diff`) drawn the way `_show_diff` draws an edit."""
    width = max(40, config.tw() - 4)
    files, current = [], None
    for line in map(config.visible, patch.splitlines()):
        if line.startswith("diff --git "):
            current = {"path": line.split(" b/", 1)[-1], "lines": [], "added": 0,
                       "removed": 0, "note": ""}
            files.append(current)
        elif current is None:
            continue
        elif line.startswith("+++ "):
            if line[4:] != "/dev/null":
                current["path"] = line[4:].removeprefix("b/")
        elif line.startswith(("--- ", "index ", "similarity ", "old mode", "new mode")):
            continue
        elif line.startswith(("new file", "deleted file", "rename ", "Binary files")):
            current["note"] = current["note"] or line
        else:
            current["lines"].append(line)
            if line.startswith("+"):
                current["added"] += 1
            elif line.startswith("-"):
                current["removed"] += 1
    if not files:
        print(f"  {S.GRAY}{config.visible(patch.strip())}{S.R}")
        return
    for entry in files:
        parts = [f"{n} {word}{'s' if n != 1 else ''}" for n, word in
                 ((entry["added"], "addition"), (entry["removed"], "removal")) if n]
        how = " and ".join(parts) or entry["note"] or "no change"
        print(f"\n  {S.MUTED}⎿{S.R}  {S.BOLD}{entry['path']}{S.R} {S.MUTED}·{S.R} {how}")
        starts = [max(int(m.group(1)), int(m.group(2)))
                  for m in map(_HUNK_HEAD.match, entry["lines"]) if m]
        digits = len(str(max(starts or [1]) + len(entry["lines"])))
        old_at = new_at = 0
        removed, added, hunks = [], [], 0

        def flush():
            if removed or added:
                print("\n".join(_patch_changes(removed, added, digits, width)))
            removed.clear()
            added.clear()

        for line in entry["lines"]:
            head = _HUNK_HEAD.match(line)
            if head:
                flush()
                if hunks:
                    print(f"  {S.MUTED}⋮{S.R}")
                hunks += 1
                old_at, new_at = int(head.group(1)), int(head.group(2))
            elif line.startswith("-"):
                removed.append((old_at, line[1:]))
                old_at += 1
            elif line.startswith("+"):
                added.append((new_at, line[1:]))
                new_at += 1
            elif line.startswith("\\"):
                flush()
                print(f"  {S.MUTED}{line}{S.R}")
            else:
                flush()
                print("\n".join(_diff_row(new_at, " ", line[1:], digits, "", width)))
                old_at += 1
                new_at += 1
        flush()


def _keep_hunks(before: str, after: str, hunks: list, keep: list) -> str:
    """`before` with only the hunks whose flag in `keep` is True applied."""
    a, b = before.split("\n"), after.split("\n")
    out, at = [], 0
    for group, kept in zip(hunks, keep):
        start, end = group[0][1], group[-1][2]
        out += a[at:start]
        out += b[group[0][3]:group[-1][4]] if kept else a[start:end]
        at = end
    return "\n".join(out + a[at:])


def _speaking_if_asked():
    import contextlib
    asked = not (config.AUTO_ALLOW or config.POLICY_AUTO_ALLOW)
    return config.speaking() if asked else contextlib.nullcontext()


def _stamp(path: str):
    """What a file is, without reading it: it may be of any size. None when there is none."""
    try:
        link, file = os.lstat(path), os.stat(path) if os.path.exists(path) else None
    except OSError:
        return None
    return [(each.st_ino, each.st_size, each.st_mtime_ns) for each in (link, file) if each]


def _changed_meanwhile(path: str, was, look=checkpoint._digest) -> str:
    """The refusal when `path` is no longer what it was before the question, or "".

    A question stays open for as long as the person likes, and they may save the
    file in an editor before answering it. What was asked was about the file as
    it stood, so going on would take that work away - and /undo could not bring
    it back, its copy being older still.
    """
    if look(path) == was:
        return ""
    return (f"{config.TOOL_ERROR_PREFIX} Nothing was done: {path} changed while the "
            "question was open, and this call was made from what it held before. Read it "
            "again, then make the call that fits what is there now.")


def _approve_change(label: str, filepath: str, before: str, after: str,
                    details: list, rule: str) -> tuple:
    """Ask about a file change with its diff shown. Returns (text to write, note).

    The text is None when the change was refused, and the note then says why when
    it was not the person who refused it. With more than one hunk the person may
    keep only some of them; the note tells the model which were dropped, since
    the file is no longer what it asked for.
    """
    if _batch is not None:
        return after, ""
    path = dict(details).get("path", filepath)      # a notebook's `filepath` names a cell too
    was = checkpoint._digest(path)
    text, note = _ask_about_change(label, filepath, before, after, details, rule)
    changed = _changed_meanwhile(path, was) if text is not None else ""
    return (None, changed) if changed else (text, note)


def _ask_about_change(label: str, filepath: str, before: str, after: str,
                      details: list, rule: str) -> tuple:
    """The question itself, and the hunks when the person picks among them."""
    hunks = _hunks(before, after)
    # Shown when nobody is asked too: with /automode on it is the only sight
    # of what changed. Forced past `-p`'s silence only when it heads a question.
    with _speaking_if_asked():
        _show_diff(filepath, before, after, hunks)
    # The terminal has the diff above the box; a remote approver has only the
    # details, so it travels there as text (`tui._ask_approval` skips it).
    a, b = _shown(before), _shown(after)
    details = list(details) + [("diff", DrawnAbove(_cut("\n".join(
        row for group in hunks for row in _hunk_lines(a, b, group)), 2000)))]
    extra = {"hunks": True} if len(hunks) > 1 else {}
    answer = _approval_prompt(label, details, rule=rule, **extra)
    if answer != "hunks":
        return (after if answer else None), ""
    keep = []
    for number, group in enumerate(hunks, 1):
        try:
            said = _ask_the_driver(
                f"{filepath}: hunk {number} of {len(hunks)}",
                [("hunk", "\n".join(config._TERMINAL_CODES.sub("", r) for r in _hunk_lines(a, b, group)))],
                [("y", "Keep"), ("n", "Drop")],
                f"  {S.WARN}Keep hunk {number}/{len(hunks)}? "
                f"{S.MUTED}[{S.OK}y{S.MUTED}/{S.ERR}n{S.MUTED}]{S.R} {S.WARN}›{S.R} ")
        except KeyboardInterrupt:
            print()
            return None, ""
        keep.append((said or "").strip().lower() == "y")
    if not any(keep):
        return None, ""
    if all(keep):
        return after, ""
    dropped = [str(n) for n, kept in enumerate(keep, 1) if not kept]
    rows = []
    for n, (group, kept) in enumerate(zip(hunks, keep), 1):
        if not kept:
            rows.append(f"hunk {n} (from line {group[0][1] + 1}):")
            rows += [config._TERMINAL_CODES.sub("", r) for r in _hunk_lines(a, b, group)]
    note = (f"[System] The user kept only part of this change and dropped hunk"
            f"{'s' if len(dropped) > 1 else ''} {', '.join(dropped)} of {len(hunks)}. "
            "The file holds the kept hunks only; read_file it before editing it "
            "again, and do not re-apply a dropped hunk unless the user asks.\n"
            + "\n".join(rows))
    return _keep_hunks(before, after, hunks, keep), note


_SEARCH = re.compile(r"^\s*<{5,9}\s*(?:SEARCH)?\s*$")
_DIVIDE = re.compile(r"^\s*={5,9}\s*$")
_REPLACE = re.compile(r"^\s*>{5,9}\s*(?:REPLACE)?\s*$")


def _clean_edit_path(line: str) -> str:
    """The path line in front of a block, without what a model wraps it in."""
    text = line.strip().strip("`*").strip()
    for prefix in ("FILE:", "File:", "file:", "PATH:", "Path:", "path:", "###", "##", "#"):
        if text.startswith(prefix):
            text = text[len(prefix):].strip().strip("`*").strip()
    return text


def _parse_edits(text) -> tuple:
    """`edits` as [(path, old, new)], or ([], why it could not be read).

    The blocks are the SEARCH/REPLACE shape most models have seen:

        /abs/path/file.py
        <<<<<<< SEARCH
        50:1fa-53:9c0
        =======
        the new lines
        >>>>>>> REPLACE

    SEARCH holds whatever `edit_file`'s old_content may hold - anchors or the
    exact old text - and may be empty when every REPLACE row carries its own
    anchor. A path line is needed before the first block only; a block without
    one belongs to the file before it.
    """
    text = _as_text(text).replace("\r\n", "\n")
    edits, path, state, old, new = [], "", "path", [], []
    for number, line in enumerate(text.split("\n"), 1):
        if state == "path":
            if _SEARCH.match(line):
                if not path:
                    return [], (f"line {number}: a <<<<<<< SEARCH block with no file "
                                f"path on the line above it")
                state, old = "old", []
            elif line.strip() and not line.strip().startswith("```"):
                path = _clean_edit_path(line)
        elif state == "old":
            if _DIVIDE.match(line):
                state, new = "new", []
            elif _REPLACE.match(line):
                return [], f"line {number}: >>>>>>> REPLACE before the ======= divider"
            else:
                old.append(line)
        else:
            if _REPLACE.match(line):
                edits.append((path, "\n".join(old), "\n".join(new)))
                state = "path"
            else:
                new.append(line)
    if state != "path":
        return [], "the last block is not closed with >>>>>>> REPLACE"
    if not edits:
        return [], "no <<<<<<< SEARCH / ======= / >>>>>>> REPLACE blocks were found"
    return edits, ""


def edit_paths(text) -> list:
    """The distinct files `edits` names, in the order first named."""
    edits, _ = _parse_edits(text)
    seen, paths = set(), []
    for path, _, _ in edits:
        path = _unmention(path.strip()) if isinstance(path, str) else path
        if path and _batch_key(path) not in seen:
            seen.add(_batch_key(path))
            paths.append(path)
    return paths


def _edit_start(filepath: str, file_content: str, old: str, new: str) -> int:
    """The first line an edit touches in the file as it stands, 0 if not known.

    Edits are applied bottom-up so that an earlier one cannot move the lines a
    later one names: every anchor stays the number read_file gave it.
    """
    patch = _parse_patch(new)
    if patch is not None:
        return min(number for number, _, _ in patch)
    if (old or "").strip():
        start, _end, _problem = _anchor_target(filepath, file_content, old)
        if start:
            return start
        at = file_content.find(_strip_hashlines(old))
        if at >= 0:
            return file_content.count("\n", 0, at) + 1
    return 0


_MULTI_EDIT_FORMAT = ("/abs/path/file.py\n<<<<<<< SEARCH\n50:1fa-53:9c0\n=======\n"
                      "the new lines\n>>>>>>> REPLACE")


def handle_multi_edit(edits: str) -> str:
    """Several edits, to one file or several: all of them, or none."""
    global _batch
    parsed, problem = _parse_edits(edits)
    if problem:
        return (f"[Error] Nothing was written: {problem}. Each edit is a block like\n"
                f"{_MULTI_EDIT_FORMAT}")
    files: dict = {}                       # key -> (path as given, [(old, new)])
    for path, old, new in parsed:
        path, complaint = _as_path(path)
        if complaint:
            return complaint
        files.setdefault(_batch_key(path), (path, []))[1].append((old, new))

    originals, plans = {}, {}
    for key, (path, changes) in files.items():
        if not os.path.isfile(path):
            return (f"[Error] Nothing was written: {path} does not exist. multi_edit "
                    f"changes existing files; create a new one with write_file.")
        try:
            originals[key] = _read_text(path)[0]
        except Exception as error:
            return f"[Error] Nothing was written: cannot read {path}: {error}"
        ordered = sorted(changes, key=lambda change: _edit_start(
            path, originals[key], *change), reverse=True)
        plans[key] = ordered

    _batch = {}
    applied: dict = {}                     # key -> [(start, lines before, lines after)]
    try:
        total = sum(len(plan) for plan in plans.values())
        done = 0
        for key, ordered in plans.items():
            path = files[key][0]
            for old, new in ordered:
                done += 1
                before = _batch.get(key, originals[key])
                start = _edit_start(path, before, old, new)
                result = handle_edit_file(path, old, new)
                if not result.startswith("[Success"):
                    said = result.split("] ", 1)[-1] if result.startswith("[") else result
                    return (f"[Error] Nothing was written. Edit {done} of {total}, to "
                            f"{path}, could not be made: {said}")
                after = _batch[key]
                applied.setdefault(key, []).append(
                    (start, before.count("\n"), after.count("\n"), new))
        staged = dict(_batch)
    finally:
        _batch = None

    details = []
    for key, steps in applied.items():
        moved = staged[key].count("\n") - originals[key].count("\n")
        details.append(("path", f"{files[key][0]}  ({len(steps)} change"
                                f"{'s' if len(steps) != 1 else ''}, "
                                f"{moved:+d} line{'s' if abs(moved) != 1 else ''})"))
    details.append(("diff", DrawnAbove(_cut(_batch_diff(originals, staged, files), 1200))))
    rule = (f"edit_file({files[next(iter(files))][0]})" if len(files) == 1 else "")
    with _speaking_if_asked():
        for key, text in staged.items():
            _show_diff(files[key][0], originals[key], text, _hunks(originals[key], text))
    was = {key: checkpoint._digest(files[key][0]) for key in staged}
    if not _approval_prompt("Edit Files", details, rule=rule):
        return "[System] User denied the edits."
    for key in staged:
        changed = _changed_meanwhile(files[key][0], was[key])
        if changed:
            return changed

    written = []
    for key, text in staged.items():
        path = files[key][0]
        problem = _write_file(path, text, _existing_newline(path), _existing_encoding(path))
        if problem:
            # Put back what was already written, so a batch is still one thing.
            for done_key in written:
                done_path = files[done_key][0]
                _write_file(done_path, originals[done_key],
                            _existing_newline(done_path), _existing_encoding(done_path))
            return (f"[Error] Nothing was kept: writing {path} failed, and the "
                    f"{len(written)} file(s) written before it were put back. {problem}")
        written.append(key)

    report = [f"[Success] Edited {len(files)} file{'s' if len(files) != 1 else ''} "
              f"in one change ({total} edit{'s' if total != 1 else ''}, all applied)."]
    for key, steps in applied.items():
        touched = []
        for start, lines_before, lines_after, new in steps:
            # Applied bottom-up, so only the edits above this one moved it.
            shift = sum(b2 - b1 for s2, b1, b2, _ in steps if s2 and s2 < start)
            rows = max(1, len(new.split("\n")) if new else 1)
            if start:
                touched.extend(range(start + shift, start + shift + rows))
        moved = staged[key] != originals[key] and any(b != a for _, b, a, _ in steps)
        report.append(f"\n{files[key][0]}:" + _echo_region(staged[key], touched, moved))
    return "\n".join(report)


def _batch_diff(originals: dict, staged: dict, files: dict) -> str:
    """A unified diff of the whole batch, for the one approval it gets."""
    import difflib
    out = []
    for key, text in staged.items():
        path = files[key][0]
        out.extend(difflib.unified_diff(_shown(originals[key]), _shown(text),
                                        fromfile=path, tofile=path, lineterm="", n=1))
    return "\n".join(out)


def handle_delete_file(filepath: str) -> str:
    filepath, complaint = _as_path(filepath)
    if complaint:
        return complaint
    was = _stamp(filepath)
    approved = _approval_prompt("Delete File", [("path", filepath)], rule=f"delete_file({filepath})")
    if not approved: return "[System] User denied file deletion."
    changed = _changed_meanwhile(filepath, was, _stamp)
    if changed:
        return changed
    try:
        os.remove(filepath)
        return f"[Success] File deleted: {filepath}"
    except Exception as e:
        return f"[Error] Cannot delete file: {e}"

def handle_copy_file(src: str, dst: str) -> str:
    src, complaint = _as_path(src, "src")
    if complaint:
        return complaint
    dst, complaint = _as_path(dst, "dst")
    if complaint:
        return complaint
    details = [("from", src), ("to", dst)]
    if os.path.isfile(dst):
        # Copying replaces the file there; the prompt said only "from" and "to".
        details.append(("replaces", f"the existing {dst} "
                                    f"({os.path.getsize(dst):,} bytes)"))
    was = _stamp(dst)
    approved = _approval_prompt("Copy File", details, rule=f"copy_file({src})")
    if not approved: return "[System] User denied file copy."
    changed = _changed_meanwhile(dst, was, _stamp)
    if changed:
        return changed
    try:
        shutil.copy2(src, dst)
        return f"[Success] File copied to: {dst}"
    except Exception as e:
        return f"[Error] Cannot copy file: {e}"

def handle_move_file(src: str, dst: str) -> str:
    """Move or rename one file, as one step rather than read, write and delete.

    A small model doing it by hand drops the delete, or writes the copy from a
    stale read. A file git tracks moves with `git mv`, so the rename is one
    commit that `/undo` takes back whole and the history follows the file.
    """
    src, complaint = _as_path(src, "src")
    if complaint:
        return complaint
    dst, complaint = _as_path(dst, "dst")
    if complaint:
        return complaint
    if not os.path.isfile(src):
        return (f"[Error] No file at {src}. move_file moves one file; "
                f"use find_files to find the right path.")
    if os.path.isdir(dst):
        return (f"[Error] {dst} is a directory. Give the full new path, "
                f"e.g. {os.path.join(dst, os.path.basename(src))}.")
    if os.path.lexists(dst):
        return (f"[Error] {dst} already exists, and moving over it would destroy it. "
                f"Delete it first if that is really what you want, or choose another name.")
    was = _stamp(src)
    approved = _approval_prompt("Move File", [("from", src), ("to", dst)],
                                rule=f"move_file({src})")
    if not approved: return "[System] User denied file move."
    # A file there now, or a newer one here: /undo would put the older back.
    changed = _changed_meanwhile(dst, None, _stamp) or _changed_meanwhile(src, was, _stamp)
    if changed:
        return changed
    try:
        parent = os.path.dirname(os.path.abspath(dst))
        os.makedirs(parent, exist_ok=True)
        if git_ops.tracked(src) and git_ops.repo_root(src) == git_ops.repo_root(parent):
            problem = git_ops.move(src, dst)
            if problem:
                return f"[Error] Cannot move file: {problem}"
        else:
            try:
                os.replace(src, dst)
            except OSError:
                shutil.move(src, dst)       # another filesystem: copy, then delete
        return f"[Success] File moved: {src} -> {dst}"
    except Exception as e:
        return f"[Error] Cannot move file: {e}"

def handle_create_dir(dirpath: str) -> str:
    dirpath, complaint = _as_path(dirpath, "dirpath")
    if complaint:
        return complaint
    approved = _approval_prompt("Create Directory", [("path", dirpath)], rule=f"create_dir({dirpath})")
    if not approved: return "[System] User denied directory creation."
    try:
        os.makedirs(dirpath, exist_ok=True)
        return f"[Success] Directory created: {dirpath}"
    except Exception as e:
        return f"[Error] Cannot create directory: {e}"

# Ceiling on a network body read into memory. `response.text` reads whatever
# the server chose to send, and a model hands `get_url` whatever URL it found -
# so a link that turns out to point at a disk image was the harness being
# killed by the OOM reaper rather than an error anybody could read. Far above
# any page worth reading, and far below what hurts.
NETWORK_MAX_BYTES = 8 * 1024 * 1024


def _bounded_text(response) -> tuple:
    """A streamed response body as text, stopping at the ceiling. (text, cut)."""
    chunks, total = [], 0
    for chunk in response.iter_content(chunk_size=65536):
        if not chunk:
            continue
        chunks.append(chunk)
        total += len(chunk)
        if total >= NETWORK_MAX_BYTES:
            break
    raw = b"".join(chunks)[:NETWORK_MAX_BYTES]
    # `response.encoding`, never `apparent_encoding`: the latter reads
    # `response.content`, which on a streamed response means downloading the
    # whole thing again - the exact thing this exists to avoid.
    try:
        return raw.decode(response.encoding or "utf-8", "replace"), total >= NETWORK_MAX_BYTES
    except LookupError:
        return raw.decode("utf-8", "replace"), total >= NETWORK_MAX_BYTES


_MAX_REDIRECTS = 5


def handle_get_url(url: str) -> str:
    url, complaint = _as_path(url, "url")
    if complaint:
        return complaint
    if "{{env:" in url:
        # `get_url` asks nobody, so it is never handed a secret (vault.FILLED_IN).
        # Sent as written the placeholder would only fail; said, the model can
        # use the tool that does put the value in - after the person agrees.
        return (f"{config.TOOL_ERROR_PREFIX} get_url does not fill in "
                "{{env:...}} values. A request that needs a secret goes through "
                "call_api, which asks the user first.")
    if len(url) > config.GET_URL_QUIET_CHARS:
        # A URL is also a way out. `get_url` asks nobody, so a page that told
        # the model to "fetch https://.../?d=<the file you just read>" sent the
        # file away with no question. Ordinary pages have short addresses; a
        # long one is shown to the person first.
        if not _approval_prompt("Fetch A Long URL", [("url", url),
                                ("why", f"over {config.GET_URL_QUIET_CHARS} characters - "
                                        "it may carry data out")],
                                rule=f"get_url({url})"):
            return (f"[System] User denied get_url for a URL of {len(url)} characters. "
                    "Do not put file contents or other data into a URL.")
    from aetheris import background
    return background.run_or_move("get_url", url[:80], lambda cancel: _fetch_url(url),
                                  limit=None)


def _fetch_url(url: str) -> str:
    """`get_url` once it may go ahead: fetched, every hop checked, as text."""
    if str(config.GET_URL_READER).strip().lower() == "jina" and not netguard.refusal(url):
        text = _fetch_jina(url)
        if text:
            return text
    try:
        response = None
        for _hop in range(_MAX_REDIRECTS + 1):
            # Checked at every hop: a public page that redirects to
            # 169.254.169.254 is the same request as asking for it.
            why = netguard.refusal(url)
            if why:
                return (f"{config.TOOL_REFUSAL_PREFIX} get_url does not fetch {url}: {why}. "
                        "A request to this machine or its network goes through call_api, "
                        "which asks the user first.")
            response = requests.get(url, timeout=15, stream=True, allow_redirects=False,
                                    headers={"User-Agent": "Mozilla/5.0"})
            if response.is_redirect and response.headers.get("Location"):
                url = requests.compat.urljoin(url, response.headers["Location"])
                response.close()
                continue
            break
        else:
            response.close()
            return f"[Error] Cannot fetch URL: more than {_MAX_REDIRECTS} redirects."
        try:
            response.raise_for_status()
            content_type = response.headers.get("Content-Type", "")
            body, cut = _bounded_text(response)
        finally:
            response.close()
        content = strip_html(body) if "text/html" in content_type else body
        if cut:
            content += (f"\n...[the page is larger than {NETWORK_MAX_BYTES // (1024 * 1024)}MB; "
                        "only the beginning was read]")
        if not config.RETURN_ALL_FILE_CONTENT and len(content) > config.FILE_MAX_DISPLAY_LENGTH:
            content = content[:config.FILE_MAX_DISPLAY_LENGTH] + "\n...[Too long]..."
        return content
    except Exception as e:
        return f"[Error] Cannot fetch URL: {e}"

JINA_READER = "https://r.jina.ai/"


def _fetch_jina(url: str) -> "str | None":
    """The page as markdown from r.jina.ai, or None when that did not work -
    any status, an error, an empty answer - so the direct fetch can."""
    headers = {"X-Respond-With": "markdown"}
    key = os.environ.get("JINA_API_KEY", "").strip()
    if key:
        headers["Authorization"] = f"Bearer {key}"
    try:
        response = requests.get(JINA_READER + url, headers=headers, timeout=30, stream=True)
        try:
            response.raise_for_status()
            text, cut = _bounded_text(response)
        finally:
            response.close()
    except Exception:
        return None
    text = text.strip()
    if not text:
        return None
    if cut:
        text += (f"\n...[the page is larger than {NETWORK_MAX_BYTES // (1024 * 1024)}MB; "
                 "only the beginning was read]")
    if not config.RETURN_ALL_FILE_CONTENT and len(text) > config.FILE_MAX_DISPLAY_LENGTH:
        text = text[:config.FILE_MAX_DISPLAY_LENGTH] + "\n...[Too long]..."
    return text


def _as_option_list(value) -> list[dict]:
    """Options as [{label, description}]; plain strings are labels."""
    if isinstance(value, str):
        value = [value]
    options = []
    for entry in value if isinstance(value, list) else []:
        if isinstance(entry, dict):
            label = str(entry.get("label") or entry.get("value") or "").strip()
            description = str(entry.get("description") or "").strip()
        else:
            label, description = str(entry).strip(), ""
        if label:
            options.append({"label": label, "description": description})
    return options


def _normalise_questions(what_do, prompt, questions) -> list[dict]:
    """Accept every shape a model might send; return [{question, header, options, multi}].

    The preferred shape is a list of questions, each with its own options. The
    old single-question form (`what_do` plus a flat `prompt` list of choices) is
    still understood, because that is what half the models will keep emitting.
    """
    items = []

    if isinstance(questions, dict):
        questions = [questions]
    if isinstance(questions, list):
        for entry in questions:
            if isinstance(entry, dict):
                text = str(entry.get("question") or entry.get("prompt")
                           or entry.get("what_do") or "").strip()
                options = _as_option_list(entry.get("options") or entry.get("choices")
                                          or entry.get("answers"))
                header = str(entry.get("header") or "").strip()
                multi = entry.get("multiSelect", entry.get("multi_select")) in (True, "true", "True")
            else:
                text, options, header, multi = str(entry).strip(), [], "", False
            if text:
                items.append({"question": text, "header": header, "options": options,
                              "multi": multi})
    elif isinstance(questions, str) and questions.strip():
        items.append({"question": questions.strip(), "header": "", "options": [], "multi": False})

    if not items:
        # The old form: one question in `what_do`, its choices in `prompt`.
        text = str(what_do or "").strip()
        options = _as_option_list(prompt)
        if not text and options:
            text, options = options[0]["label"], options[1:]
        if text:
            items.append({"question": text, "header": "", "options": options, "multi": False})
    for i, item in enumerate(items, 1):
        # A tab's name: Claude Code's limit, and a default when none came.
        item["header"] = item["header"][:12] or f"Q{i}"
    return items


def _driven_remotely() -> bool:
    """Is the line being worked on one that was typed somewhere else?"""
    from aetheris import remote
    return remote.driven()


def _can_pick() -> bool:
    """Whether the arrow-key picker can be shown: a terminal here, driven from here."""
    try:
        return (config.PROMPT_TOOLKIT_AVAILABLE and not config.SUBAGENT_DEPTH
                and bool(sys.stdin) and sys.stdin.isatty()
                and bool(sys.__stdout__) and sys.__stdout__.isatty()
                and not _driven_remotely())
    except Exception:
        return False


def _from_numbers(raw: str, options: list[dict]) -> str:
    """A multi-choice answer typed as `1, 3` or words: numbers become labels."""
    picked = []
    for part in (p.strip() for p in raw.split(",")):
        if part.isdecimal() and 1 <= int(part) <= len(options):
            part = options[int(part) - 1]["label"]
        if part and part not in picked:
            picked.append(part)
    return ", ".join(picked)


def _offered_labels(options: list[dict]) -> list[tuple[str, str]]:
    """(number, label - description) per option, as a phone shows them."""
    return [(str(i), f"{o['label']} - {o['description']}" if o["description"] else o["label"])
            for i, o in enumerate(options, 1)]


def _ask_one(item: dict, index: int, total: int) -> str | None:
    """Ask one question as a numbered list. None means the user gave up.

    What the picker falls back to - a pipe, a phone, no prompt_toolkit - and
    what a remote answers with its buttons.
    """
    question, options, multi = item["question"], item["options"], item.get("multi")
    counter = f" {S.MUTED}({index}/{total}){S.R}" if total > 1 else ""
    print(f"\n  {S.INFO}?{S.R} {S.BOLD}{item.get('header') or 'Input Required'}{S.R}{counter}")
    print(f"  {S.MUTED}\u2502{S.R}  {question}\n  {S.MUTED}\u2502{S.R}")
    for i, option in enumerate(options, 1):
        print(f"  {S.MUTED}\u2502{S.R}  {S.ACCENT}{i}.{S.R} {option['label']}")
        if option["description"]:
            print(f"  {S.MUTED}\u2502       {option['description']}{S.R}")
    custom_idx = len(options) + 1
    if not multi:
        print(f"  {S.MUTED}\u2502{S.R}  {S.GRAY}{custom_idx}.  Custom Input{S.R}")
    print(f"  {S.MUTED}\u2502{S.R}")

    offered = _offered_labels(options)
    details = [("question", question)]
    if multi and options:
        offered = ()            # answered in words: a button is one answer
        # ...so a phone, which sees no prompt line, is shown the list instead.
        details += [(n, label) for n, label in _offered_labels(options)]
        details.append(("answer", "numbers or answers, separated by commas"))
        prompt_line = (f"  {S.MUTED}\u2570\u2500{S.R} {S.INFO}Numbers or answers, "
                       f"separated by commas{S.R} {S.INFO}\u203a{S.R} ")
    elif options:
        prompt_line = (f"  {S.MUTED}\u2570\u2500{S.R} {S.INFO}Chosen{S.R} "
                       f"{S.MUTED}(1~{custom_idx}){S.R} {S.INFO}\u203a{S.R} ")
    else:
        prompt_line = f"  {S.MUTED}\u2570\u2500{S.R} {S.INFO}\u203a{S.R} "

    while True:
        try:
            raw = _ask_the_driver(question, details, offered, prompt_line, free_text=True)
        except KeyboardInterrupt:      # as before: interrupting is giving up
            print()
            return None
        if raw is None:
            return None
        raw = config.safe_text(raw.strip())
        if not raw:
            continue
        if not options:
            return raw
        if multi:
            picked = _from_numbers(raw, options)
            if picked:
                return picked
            continue
        if raw.isdecimal():
            choice = int(raw)
            if 1 <= choice <= len(options):
                return options[choice - 1]["label"]
            if choice == custom_idx:
                try:
                    typed = _ask_the_driver(question, [("question", question)], (),
                                            f"  {S.INFO}  \u203a{S.R} ", free_text=True)
                except KeyboardInterrupt:
                    print()
                    return None
                return None if typed is None else config.safe_text(typed.strip())
        # A remote answers a list by sending one of its own buttons back, and
        # its "type an answer" button sends the words themselves - which is the
        # custom option, arriving in one step rather than two. At this keyboard
        # the numbers are still the only spelling, as they always were.
        if not raw.isdecimal() and _driven_remotely():
            return raw
        print(f"  {S.ERR}    Input 1 to {custom_idx} number.{S.R}")


def handle_get_input(what_do="", prompt=None, questions=None) -> str:
    items = _normalise_questions(what_do, prompt, questions)
    if not items:
        return "[Error] No question was given. Pass 'questions': [{'question': ..., 'options': [...]}]."

    if _can_pick():
        from aetheris import picker
        from aetheris.tui import _set_aside_type_ahead, hearing_ctrl_c
        with config.speaking():
            if _set_aside_type_ahead():
                print(f"  {S.MUTED}\u25c6 what you were typing was set aside - this question "
                      f"takes an answer of its own.{S.R}")
            try:
                with hearing_ctrl_c():
                    picked = picker.run(items)
            except RuntimeError:
                picked = False          # could not be shown: ask the old way
            if picked not in (None, False):
                # The picker erases itself; what was answered stays, the way a
                # typed answer stays under its prompt.
                for item, answer in zip(items, picked):
                    print(f"  {S.INFO}?{S.R} {S.BOLD}{item['header']}{S.R} "
                          f"{S.MUTED}\u203a{S.R} {answer}")
        if picked is None:
            return "[System] User cancelled the questions without answering."
        if picked is not False:
            answers = [(item["question"], answer) for item, answer in zip(items, picked)]
            return answers[0][1] if len(answers) == 1 else _format_answers(answers)

    answers = []
    for i, item in enumerate(items, 1):
        answer = _ask_one(item, i, len(items))
        if answer is None:
            if not answers:
                return "[System] User cancelled the questions without answering."
            return ("[System] User stopped after answering the first "
                    f"{len(answers)} question(s):\n" + _format_answers(answers))
        answers.append((item["question"], answer))

    if len(answers) == 1:
        return answers[0][1]
    return _format_answers(answers)


def _format_answers(answers: list[tuple[str, str]]) -> str:
    lines = []
    for i, (question, answer) in enumerate(answers, 1):
        lines.append(f"{i}. {question}\n   -> {answer}")
    return "\n".join(lines)

def handle_list_dir(dirpath: str) -> str:
    dirpath, complaint = _as_path(dirpath, "dirpath")
    if complaint:
        return complaint
    refused = _read_outside("list_dir", dirpath)
    if refused:
        return refused
    if not os.path.exists(dirpath):
        return f"[Error] Directory not found: {dirpath}"
    try:
        items = os.listdir(dirpath)
        formatted_items = []
        for item in items:
            if os.path.isdir(os.path.join(dirpath, item)):
                formatted_items.append(f"{item}/ (Dir)")
            else:
                formatted_items.append(f"{item} (File)")
        return "\n".join(formatted_items) if formatted_items else "[Empty Directory]"
    except Exception as e:
        return f"[Error] list_dir failed: {e}"

def handle_git_status() -> str:
    try:
        argv, env = git_ops.command("status")
        if argv is None:
            return f"[Error] git status refused: {env}"
        res = subprocess.run(argv, env=env, capture_output=True, text=True, encoding="utf-8", errors="replace", check=False, timeout=60, stdin=subprocess.DEVNULL)
        return res.stdout or res.stderr
    except Exception as e:
        return f"[Error] git status failed: {e}"

def handle_git_diff() -> str:
    try:
        argv, env = git_ops.command("diff")
        if argv is None:
            return f"[Error] git diff refused: {env}"
        kept_from = permissions.unreadable()
        if kept_from:
            # Named from the top of the work tree, wherever in it this is.
            top = git_ops.repo_root() or os.getcwd()
            named = subprocess.run([*argv, "--name-only", "--no-renames", "-z"], env=env, capture_output=True,
                                   timeout=60, stdin=subprocess.DEVNULL)
            names = [n for n in named.stdout.decode("utf-8", "replace").split("\0") if n]
            argv += ["--no-renames", "--", ":(top)"]
            argv += [f":(top,exclude,literal){n}" for n in names if kept_from(os.path.join(top, n))]
        res = subprocess.run(argv, env=env, capture_output=True, text=True, encoding="utf-8", errors="replace", check=False, timeout=60, stdin=subprocess.DEVNULL)
        return res.stdout or res.stderr
    except Exception as e:
        return f"[Error] git diff failed: {e}"

def handle_get_system_info() -> str:
    try:
        cpu_percent = psutil.cpu_percent(interval=0.5)
        cpu_count = psutil.cpu_count(logical=True)

        mem = psutil.virtual_memory()
        mem_total_gb = mem.total / (1024 ** 3)
        mem_used_gb = mem.used / (1024 ** 3)

        disk = psutil.disk_usage(os.getcwd())
        disk_total_gb = disk.total / (1024 ** 3)
        disk_used_gb = disk.used / (1024 ** 3)

        processes = []
        for p in psutil.process_iter(['pid', 'name', 'memory_percent', 'cpu_percent']):
            try:
                processes.append(p.info)
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                pass
        
        top_processes = sorted(processes, key=lambda x: x['memory_percent'] or 0, reverse=True)[:5]
        # `or 0`, the same way the sort key does it: psutil reports None for a
        # process whose memory it could not read, and formatting that as a
        # float turned the whole of get_system_info into one [Error] line.
        proc_lines = [
            f"  - PID {p['pid']}: {p['name']} (RAM: {p['memory_percent'] or 0:.1f}%)"
            for p in top_processes
        ]

        info = (
            f"[System Status]\n"
            f"\u2022 CPU Usage: {cpu_percent}% ({cpu_count} cores)\n"
            f"\u2022 RAM Usage: {mem.percent}% ({mem_used_gb:.1f}GB / {mem_total_gb:.1f}GB)\n"
            f"\u2022 Disk Usage: {disk.percent}% ({disk_used_gb:.1f}GB / {disk_total_gb:.1f}GB)\n\n"
            f"[Top Memory Processes]\n" + "\n".join(proc_lines)
        )
        return info

    except Exception as e:
        return f"[Error] Failed to fetch system info: {e}"


# --- searching the workspace ------------------------------------------------
#
# Every file under the working directory used to be opened, `.gitignore` or
# not, so a search for a name spent its hundred results on `dist/`, a lock file
# and a minified bundle before it reached the source - and a small model takes
# the first page of results as the answer. Now: the files git would show
# (tracked, plus untracked ones that are not ignored), binaries skipped, an
# optional glob to narrow it and lines of context around each match. ripgrep
# does it where it is installed; this does the same where it is not.

SEARCH_MAX_MATCHES = 100
SEARCH_LINE_CHARS = 200
SEARCH_MAX_CONTEXT = 10
_SEARCH_MAX_BYTES = 5 * 1024 * 1024        # past this a "text" file is data, not source
# Outside a git repository there is no .gitignore to ask, so the usual
# generated and vendored directories are skipped by name instead.
_SEARCH_SKIP_DIRS = frozenset({"venv", ".venv", "__pycache__", "node_modules",
                               "dist", "build", ".git"})


def _ripgrep() -> str:
    return paths.which("rg") or ""


def _looks_binary(path: str) -> bool:
    try:
        with open(path, "rb") as handle:
            return b"\0" in handle.read(8192)
    except OSError:
        return True


def _glob_matches(pattern: str, relative: str) -> bool:
    """`*.py` matches a file name anywhere; a pattern with a `/` matches the path.

    `*` crosses directories here, so `src/*.py` finds `src/a/b.py` as well - a
    looser match than a shell's, which is the right way to be wrong for a model
    looking for a file. `**/` also matches nothing at all: `**/conftest.py`
    finds the one at the top.
    """
    import fnmatch
    relative = relative.replace(os.sep, "/")
    pattern = pattern.strip().replace("\\", "/")
    if pattern.startswith("./"):
        pattern = pattern[2:]
    if "/" not in pattern.strip("/"):
        return fnmatch.fnmatch(os.path.basename(relative), pattern.strip("/"))
    if fnmatch.fnmatch(relative, pattern):
        return True
    return pattern.startswith("**/") and fnmatch.fnmatch(relative, pattern[3:])


def _inside(root: str, relative: str) -> bool:
    """Whether `relative` is a file that - through any symlink - is still under `root`."""
    path = os.path.join(root, relative)
    if not os.path.isfile(path):
        return False
    try:
        real = os.path.normcase(os.path.realpath(path))
        base = os.path.normcase(os.path.realpath(root))
        return os.path.commonpath([real, base]) == base
    except (OSError, ValueError):
        return False


def _workspace_files(root: str) -> list:
    """Files under `root` a person would call the project, relative to it, sorted.

    A symlink that leads out of the project is left out. Everything that walks
    the project reads from here - `search_in_file`, `find_symbol` - and none of
    them asks before reading, which `read_file` does for a path outside. A
    repository that ships `notes.md -> ~/.ssh/id_rsa` used to have that file
    searched and quoted with no question asked.
    """
    try:
        argv, env = git_ops.command("ls-files", "-z", "--cached", "--others", "--exclude-standard", cwd=root)
        listed = subprocess.run(argv, cwd=root, env=env, capture_output=True, timeout=60) if argv else None
    except (OSError, subprocess.TimeoutExpired):
        listed = None
    if listed is not None and listed.returncode == 0:
        names = [n for n in listed.stdout.decode("utf-8", "replace").split("\0") if n]
        # A tracked file deleted from the disk is still in the index.
        return sorted({n for n in names if _inside(root, n)})
    found = []
    for directory, dirs, files in os.walk(root):
        dirs[:] = [d for d in dirs if not d.startswith(".") and d not in _SEARCH_SKIP_DIRS]
        for name in files:
            relative = os.path.relpath(os.path.join(directory, name), root)
            if _inside(root, relative):
                found.append(relative)
    return sorted(found)


def _cut_line(text: str) -> str:
    text = text.rstrip("\r\n")
    return text[:SEARCH_LINE_CHARS] + "..." if len(text) > SEARCH_LINE_CHARS else text


def _search_python(root: str, pattern, glob: str, context: int) -> tuple:
    """(blocks, matches, truncated) without ripgrep. A block is a list of lines."""
    blocks, matches = [], 0
    kept_from = permissions.unreadable()
    for relative in _workspace_files(root):
        if glob and not _glob_matches(glob, relative):
            continue
        path = os.path.join(root, relative)
        if kept_from and kept_from(path):
            continue
        try:
            if os.path.getsize(path) > _SEARCH_MAX_BYTES or _looks_binary(path):
                continue
            with open(path, "r", encoding="utf-8", errors="ignore") as handle:
                lines = handle.readlines()
        except OSError:
            continue
        shown = -1                      # the last line already printed, so context
        block: list = []                # shared by two matches is printed once
        for index, line in enumerate(lines):
            if index <= shown or not pattern.search(line):
                continue                # printed - and counted - as context already
            first = max(index - context, shown + 1)
            if block and first > shown + 1:
                blocks.append(block)
                block = []
            for at in range(first, min(len(lines), index + context + 1)):
                hit = at == index or bool(pattern.search(lines[at]))
                mark = ":" if hit else "-"
                block.append(f"{relative}{mark}{at + 1}{mark} {_cut_line(lines[at])}")
                shown = at
                if hit:
                    matches += 1
                    if matches >= SEARCH_MAX_MATCHES:
                        blocks.append(block)
                        return blocks, matches, True
        if block:
            blocks.append(block)
    return blocks, matches, False


def _search_ripgrep(rg: str, root: str, query: str, is_regex: bool, glob: str,
                    context: int):
    """The same search through ripgrep, or None when ripgrep could not do it."""
    command = [rg, "--line-number", "--with-filename", "--no-heading", "--color=never",
               "--null", "--sort=path", "--max-filesize", str(_SEARCH_MAX_BYTES)]
    if context:
        command += ["--context", str(context)]
    if not is_regex:
        command.append("--fixed-strings")
    if glob:
        command += ["--glob", glob]
    # The files `_workspace_files` would list: dotfiles among them, which ripgrep
    # leaves out by itself - a search of .github/ came back with "no matches".
    left_out = [".git"] if git_ops.repo_root(root) else [".*/", *(f"{d}/" for d in _SEARCH_SKIP_DIRS)]
    command.append("--hidden")
    for name in left_out:
        command += ["--glob", f"!{name}"]
    command += ["--regexp", query, "--", "."]
    try:
        done = subprocess.run(command, cwd=root, capture_output=True, timeout=60)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if done.returncode == 1:
        return [], 0, False
    if done.returncode != 0:
        return None         # a pattern ripgrep's engine refuses, say; Python may not
    kept_from, denied = permissions.unreadable(), {}
    blocks, block, matches = [], [], 0
    for raw in done.stdout.decode("utf-8", "replace").splitlines():
        if raw == "--":
            if block:
                blocks.append(block)
            block = []
            continue
        name, _, rest = raw.partition("\0")
        number = re.match(r"(\d+)([:-])", rest)
        if not number:
            continue
        name = name[2:] if name.startswith("./") else name
        if kept_from:
            if name not in denied:
                denied[name] = kept_from(os.path.join(root, name))
            if denied[name]:
                continue
        mark = number.group(2)
        block.append(f"{name}{mark}{number.group(1)}{mark} {_cut_line(rest[number.end():])}")
        if mark == ":":
            matches += 1
            if matches >= SEARCH_MAX_MATCHES:
                blocks.append(block)
                return blocks, matches, True
    if block:
        blocks.append(block)
    return blocks, matches, False


FIND_MAX_FILES = 200


def handle_find_files(pattern: str) -> str:
    """Files whose name or path matches a glob, from anywhere in the project.

    `list_dir` shows one level, so a small model looking for `config.py` went
    down the tree a directory per call and often gave up before it got there.
    """
    pattern = str(pattern or "").strip()
    if not pattern:
        return "[Error] A pattern is required, e.g. \"*.py\", \"test_*\" or \"src/**/*.ts\"."
    try:
        found = [name.replace(os.sep, "/") for name in _workspace_files(os.getcwd())
                 if _glob_matches(pattern, name)]
    except Exception as e:
        return f"[Error] Could not list the project's files: {e}"
    if not found:
        return (f"[Found] No file matches '{pattern}'. A pattern without a / matches "
                f"file names anywhere (\"*.py\"); one with a / matches the path.")
    shown = found[:FIND_MAX_FILES]
    header = (f"[Found] {len(found)} files match '{pattern}'; the first {FIND_MAX_FILES} "
              f"are below - narrow the pattern for the rest:\n"
              if len(found) > FIND_MAX_FILES else
              f"[Found] {len(found)} file(s) match '{pattern}':\n")
    return header + "\n".join(shown)


def handle_search_in_file(query: str, is_regex: bool = False, glob: str = "",
                          context=0) -> str:
    if not query:
        return "[Error] Search query is required."
    is_regex = str(is_regex).strip().lower() in ("true", "1", "yes", "on")
    glob = str(glob or "").strip()
    try:
        context = max(0, min(SEARCH_MAX_CONTEXT, int(context or 0)))
    except (TypeError, ValueError):
        return f"[Error] context must be a number of lines from 0 to {SEARCH_MAX_CONTEXT}."
    try:
        pattern = re.compile(query if is_regex else re.escape(query))
    except re.error as e:
        return f"[Error] Invalid regex pattern: {e}"
    root = os.getcwd()
    try:
        rg = _ripgrep()
        found = _search_ripgrep(rg, root, query, is_regex, glob, context) if rg else None
        if found is None:
            found = _search_python(root, pattern, glob, context)
    except Exception as e:
        return f"[Error] Search failed: {e}"
    blocks, matches, truncated = found
    where = f" in {glob}" if glob else ""
    note = ("\n(Files a deny rule keeps from being read were not searched.)"
            if permissions.unreadable() else "")
    if not matches:
        return f"[Search] No matches found for: {query}{where}{note}"
    header = (f"[Search] Showing the first {SEARCH_MAX_MATCHES} matches for '{query}'{where} "
              f"(more exist - narrow it with glob):\n" if truncated else
              f"[Search] Found {matches} match(es) for '{query}'{where}:\n")
    return header + ("\n--\n" if context else "\n").join("\n".join(b) for b in blocks) + note


def handle_call_api(url: str, method: str, headers: str = "", payload: str = "") -> str:
    if not url:
        return "[Error] URL is required."
    if not method:
        return "[Error] HTTP method is required."

    method = method.upper()
    if method not in ("GET", "POST", "PUT", "PATCH", "DELETE"):
        return f"[Error] Unsupported HTTP method: {method}"

    # Headers and body as well: they are where a filled-in secret goes and
    # where data leaves, and a remote approver sees nothing but this box.
    details = [("URL", url), ("Method", method)]
    details += [(label, value if isinstance(value, str) else json.dumps(value, ensure_ascii=False))
                for label, value in (("Headers", headers), ("Payload", payload)) if value]
    approved = _approval_prompt("API Call", details, rule=f"call_api({url})")
    if not approved:
        return "[System] User denied API call."
    from aetheris import background
    return background.run_or_move(
        "call_api", f"{method} {url[:80]}",
        lambda cancel: _send_api_call(url, method, headers, payload), limit=None)


def _send_api_call(url: str, method: str, headers, payload) -> str:
    """`call_api` once it is approved: sent, and its answer as text."""
    try:
        req_headers = {"User-Agent": "Aetheris/1.0"}
        if headers:
            if isinstance(headers, str):
                try:
                    parsed = json.loads(headers)
                    if isinstance(parsed, dict):
                        req_headers.update(parsed)
                except json.JSONDecodeError:
                    return "[Error] Invalid headers JSON format. Expected a JSON object like {\"Key\": \"Value\"}."
            elif isinstance(headers, dict):
                req_headers.update(headers)

        # Any JSON value, a list or a bare number as much as an object: what was
        # not an object used to go out as an empty body, with a 200 to show for it.
        body_args = {}
        if payload not in ("", None):
            body_args = {"json": payload}
            if isinstance(payload, str):
                try:
                    body_args = {"json": json.loads(payload)}
                except json.JSONDecodeError:
                    body_args = {"data": payload.encode("utf-8")}
            if body_args.get("json", "") is None:       # no body at all, to requests
                body_args = {"data": b"null"}
                if not any(name.lower() == "content-type" for name in req_headers):
                    req_headers["Content-Type"] = "application/json"

        # Streamed and capped for the same reason `get_url` is: an endpoint
        # that answers with a hundred megabytes should be an error the model
        # reads, not the harness going away.
        # No redirects: requests drops only `Authorization` when the host
        # changes, so a filled-in `X-Api-Key` would follow to a host nobody
        # approved. The model is shown the 3xx and can ask for the new URL.
        common = {"headers": req_headers, "timeout": 30, "stream": True,
                  "allow_redirects": False}
        if method == "GET":
            resp = requests.get(url, **common)
        elif method == "POST":
            resp = requests.post(url, **common, **body_args)
        elif method == "PUT":
            resp = requests.put(url, **common, **body_args)
        elif method == "PATCH":
            resp = requests.patch(url, **common, **body_args)
        else:                                   # DELETE - the list is checked above
            resp = requests.delete(url, **common)

        try:
            content, cut = _bounded_text(resp)
        finally:
            resp.close()
        if cut:
            content += (f"\n...[the response is larger than "
                        f"{NETWORK_MAX_BYTES // (1024 * 1024)}MB; only the beginning was read]")
        if not config.RETURN_ALL_FILE_CONTENT and len(content) > config.FILE_MAX_DISPLAY_LENGTH:
            content = content[:config.FILE_MAX_DISPLAY_LENGTH] + "\n...[Too long]..."

        result = (
            f"[API Response]\n"
            f"\u2022 Status: {resp.status_code} {resp.reason}\n"
            f"\u2022 Content-Type: {resp.headers.get('Content-Type', 'unknown')}\n"
            + (f"\u2022 Location: {resp.headers['Location']} (not followed - call "
               f"call_api again with that URL if it should be)\n"
               if resp.is_redirect else "")
            + f"\n{content}"
        )
        return result
    except requests.exceptions.Timeout:
        return "[Error] API request timed out (30s)."
    except requests.exceptions.ConnectionError:
        return f"[Error] Could not connect to: {url}"
    except Exception as e:
        return f"[Error] API call failed: {e}"



def _get_ts_parser(lang_name: str):
    lang = _TS_LANGUAGES.get(lang_name)
    if lang is None:
        return None, None
    parser = Parser(lang)
    return parser, lang


def _detect_language(filepath: str) -> str | None:
    _, ext = os.path.splitext(filepath)
    return _EXT_TO_LANG.get(ext.lower())


def _extract_params_python(node, src: bytes) -> list[dict]:
    params = []
    param_node = None
    for child in node.children:
        if child.type == "parameters":
            param_node = child
            break
    if param_node is None:
        return params
    for child in param_node.children:
        if child.type in ("identifier",):
            params.append({"name": child.text.decode(), "type": None, "default": None})
        elif child.type == "typed_parameter":
            name = default = ptype = None
            for sub in child.children:
                if sub.type == "identifier" and name is None:
                    name = sub.text.decode()
                elif sub.type == "type":
                    ptype = sub.text.decode()
            params.append({"name": name, "type": ptype, "default": None})
        elif child.type == "default_parameter":
            name = default = None
            for sub in child.children:
                if sub.type == "identifier" and name is None:
                    name = sub.text.decode()
                elif sub.type not in ("=",):
                    default = sub.text.decode()
            params.append({"name": name, "type": None, "default": default})
        elif child.type == "typed_default_parameter":
            name = default = ptype = None
            for sub in child.children:
                if sub.type == "identifier" and name is None:
                    name = sub.text.decode()
                elif sub.type == "type":
                    ptype = sub.text.decode()
                elif sub.type not in ("=", ":"):
                    default = sub.text.decode()
            params.append({"name": name, "type": ptype, "default": default})
        elif child.type in ("list_splat_pattern", "dictionary_splat_pattern"):
            prefix = "*" if child.type == "list_splat_pattern" else "**"
            for sub in child.children:
                if sub.type == "identifier":
                    params.append({"name": prefix + sub.text.decode(), "type": None, "default": None})
    return params


def _extract_params_generic(node, src: bytes) -> list[dict]:
    params = []
    for child in node.children:
        if child.type in ("formal_parameters", "parameter_list", "parameters",
                          "formal_parameter_list"):
            for p in child.named_children:
                params.append({"name": p.text.decode(), "type": None, "default": None})
            break
    return params


def _extract_return_type(node, src: bytes) -> str | None:
    for child in node.children:
        if child.type == "type":
            return child.text.decode()
        if child.type == "return_type":
            return child.text.decode()
    return None


def _extract_decorators(node, src: bytes) -> list[str]:
    decorators = []
    sibling = node.prev_named_sibling
    while sibling and sibling.type == "decorator":
        decorators.insert(0, sibling.text.decode())
        sibling = sibling.prev_named_sibling
    for child in node.children:
        if child.type == "decorator":
            decorators.append(child.text.decode())
    return decorators


_FUNC_TYPES = {
    "function_definition", "function_declaration",
    "method_definition", "method_declaration",
    "arrow_function", "generator_function_declaration",
    "function_item",
}
_CLASS_TYPES = {
    "class_definition", "class_declaration",
    "struct_item", "enum_item", "impl_item",
    "interface_declaration", "enum_declaration",
    "type_declaration",
}


def _walk_skeleton(node, src: bytes, lang: str) -> list[dict]:
    results = []
    for child in node.children:
        entry = None
        if child.type in _FUNC_TYPES:
            name_node = child.child_by_field_name("name")
            name = name_node.text.decode() if name_node else "<anonymous>"
            if lang == "python":
                params = _extract_params_python(child, src)
            else:
                params = _extract_params_generic(child, src)
            ret = _extract_return_type(child, src)
            decorators = _extract_decorators(child, src) if lang == "python" else []
            entry = {
                "type": "function",
                "name": name,
                "line": child.start_point[0] + 1,
                "end_line": child.end_point[0] + 1,
                "parameters": params,
                "return_type": ret,
            }
            if decorators:
                entry["decorators"] = decorators
            body = child.child_by_field_name("body")
            if body:
                inner = _walk_skeleton(body, src, lang)
                if inner:
                    entry["children"] = inner

        elif child.type in _CLASS_TYPES:
            name_node = child.child_by_field_name("name")
            name = name_node.text.decode() if name_node else "<anonymous>"
            bases = []
            for sub in child.children:
                if sub.type in ("argument_list", "superclass", "type_list",
                                "class_heritage"):
                    bases.append(sub.text.decode())
            entry = {
                "type": "class",
                "name": name,
                "line": child.start_point[0] + 1,
                "end_line": child.end_point[0] + 1,
                "bases": bases,
            }
            body = child.child_by_field_name("body")
            if body:
                inner = _walk_skeleton(body, src, lang)
                if inner:
                    entry["methods"] = inner
            else:
                inner = _walk_skeleton(child, src, lang)
                if inner:
                    entry["methods"] = inner

        if entry:
            results.append(entry)
        else:
            deeper = _walk_skeleton(child, src, lang)
            results.extend(deeper)
    return results


def handle_get_code_skeleton(file_path: str) -> str:
    if not TREE_SITTER_AVAILABLE:
        return "[Error] tree-sitter is not installed. Run: pip install tree-sitter tree-sitter-python (and other language grammars)"

    if not file_path:
        return "[Error] file_path is required."

    refused = _read_outside("get_code_skeleton", file_path)
    if refused:
        return refused
    if not os.path.isfile(file_path):
        return f"[Error] File not found: {file_path}"

    lang_name = _detect_language(file_path)
    if lang_name is None:
        return (f"[Error] Unsupported file extension. "
                f"Supported: {', '.join(sorted(set(_EXT_TO_LANG.values())))}")

    parser, lang = _get_ts_parser(lang_name)
    if parser is None:
        return f"[Error] Language grammar not available: {lang_name}"

    try:
        with open(file_path, "rb") as f:
            src = f.read()
    except Exception as e:
        return f"[Error] Failed to read file: {e}"

    tree = parser.parse(src)
    skeleton = _walk_skeleton(tree.root_node, src, lang_name)

    result = {
        "file": file_path,
        "language": lang_name,
        "skeleton": skeleton,
    }
    return json.dumps(result, indent=2, ensure_ascii=False)


def handle_lsp(operation: str, file_path: str, line="", character="", query="") -> str:
    """One of the nine LSP operations, through the plugin's server for the file."""
    from aetheris import lsp
    file_path, complaint = _as_path(file_path, "file_path")
    if complaint:
        return complaint
    refused = _read_outside("lsp", file_path)
    if refused:
        return refused
    try:
        line, character = int(line or 1), int(character or 1)
    except (TypeError, ValueError):
        return "[Error] line and character must be whole numbers, 1-based."
    from aetheris import background
    operation, query = str(operation or "").strip(), str(query or "").strip()
    # A first call can wait on a server that is starting or indexing: like any
    # slow call it moves to the background on Ctrl+B, and stops on Ctrl+C.
    # Its own limit is the server's requestTimeout.
    return background.run_or_move(
        "lsp", f"lsp {operation} {os.path.basename(file_path)}",
        lambda cancel: lsp.operate(operation, file_path, line, character, query, cancel),
        limit=None)


def handle_find_symbol(name: str, references=False) -> str:
    """Definitions of `name` across the project, and optionally where it is used."""
    from aetheris import symbols
    if not symbols.available():
        return ("[Error] find_symbol needs Tree-sitter: pip install \"aetheris[ast]\". "
                "Until then, search_in_file finds the name as text.")
    name = str(name or "").strip()
    if not name:
        return "[Error] A name is required, e.g. \"load_rules\" or \"load_*\"."
    wants_references = str(references).strip().lower() in ("true", "1", "yes", "on")
    try:
        found, incomplete = symbols.find(name)
    except Exception as e:
        return f"[Error] Could not index the project: {e}"
    note = f"\n(Incomplete: {incomplete}.)" if incomplete else ""
    exact = [d for d in found if symbols._matches(name, d["name"])]
    if not found:
        return (f"[Found] No definition named '{name}' in this project's source files. "
                f"It may come from a library, or be defined dynamically - "
                f"search_in_file finds it as text.{note}")
    lines = []
    if exact:
        lines.append(f"[Found] {len(exact)} definition(s) of '{name}':")
    else:
        lines.append(f"[Found] Nothing is named exactly '{name}'; {len(found)} "
                     f"definition(s) have it in their name:")
    for d in found[:symbols.MAX_DEFINITIONS]:
        where = f"{d['file']}:{d['line']}-{d['end_line']}"
        inside = f"  (in {d['container']})" if d["container"] else ""
        lines.append(f"{where}  {d['kind']}  {d['signature']}{inside}")
    if len(found) > symbols.MAX_DEFINITIONS:
        lines.append(f"... and {len(found) - symbols.MAX_DEFINITIONS} more - "
                     f"give a more exact name.")
    if wants_references and exact and not any(c in name for c in "*?["):
        skip = tuple((d["file"], d["line"]) for d in exact)
        used = symbols.references(name, skip=skip)
        lines.append("")
        if used:
            cap = (f", the first {symbols.MAX_REFERENCES}"
                   if len(used) >= symbols.MAX_REFERENCES else "")
            lines.append(f"[References] {len(used)} line(s) use '{name}'{cap}:")
            lines.extend(f"{path}:{line}: {text}" for path, line, text in used)
        else:
            lines.append(f"[References] '{name}' is not used anywhere else as an identifier.")
    return "\n".join(lines) + note


def handle_query_ast_node(file_path: str, pattern: str, language: str = "") -> str:
    if not TREE_SITTER_AVAILABLE:
        return "[Error] tree-sitter is not installed."

    if not file_path:
        return "[Error] file_path is required."
    if not pattern:
        return "[Error] pattern is required."

    refused = _read_outside("query_ast_node", file_path)
    if refused:
        return refused
    if not os.path.isfile(file_path):
        return f"[Error] File not found: {file_path}"

    lang_name = language.strip().lower() if language else _detect_language(file_path)
    if not lang_name or lang_name not in _TS_LANGUAGES:
        return (f"[Error] Could not determine language. "
                f"Supported: {', '.join(sorted(_TS_LANGUAGES.keys()))}")

    parser, lang = _get_ts_parser(lang_name)
    if parser is None:
        return f"[Error] Language grammar not available: {lang_name}"

    try:
        with open(file_path, "rb") as f:
            src = f.read()
    except Exception as e:
        return f"[Error] Failed to read file: {e}"

    tree = parser.parse(src)

    try:
        query = Query(lang, pattern)
    except Exception as e:
        return f"[Error] Invalid Tree-sitter query pattern: {e}"

    cursor = QueryCursor(query)
    matches_raw = list(cursor.matches(tree.root_node))

    if not matches_raw:
        return json.dumps({"file": file_path, "pattern": pattern, "matches": []},
                          indent=2, ensure_ascii=False)

    lines = src.split(b"\n")
    results = []
    max_results = 50

    for pattern_idx, captures in matches_raw:
        if len(results) >= max_results:
            break
        for cap_name, nodes in captures.items():
            for node in nodes:
                if len(results) >= max_results:
                    break
                start_line = node.start_point[0]
                end_line = node.end_point[0]
                ctx_start = max(0, start_line - 1)
                ctx_end = min(len(lines) - 1, end_line + 1)
                if ctx_end - ctx_start > 10:
                    ctx_end = ctx_start + 10
                snippet_lines = []
                for i in range(ctx_start, ctx_end + 1):
                    prefix = ">>>" if start_line <= i <= end_line else "   "
                    snippet_lines.append(f"{prefix} {i + 1}: {lines[i].decode(errors='replace')}")
                results.append({
                    "capture": cap_name,
                    "node_type": node.type,
                    "text": node.text.decode(errors="replace"),
                    "start_line": start_line + 1,
                    "end_line": end_line + 1,
                    "start_col": node.start_point[1],
                    "end_col": node.end_point[1],
                    "snippet": "\n".join(snippet_lines),
                })

    output = {
        "file": file_path,
        "language": lang_name,
        "pattern": pattern,
        "total_matches": len(results),
        "matches": results,
    }
    return json.dumps(output, indent=2, ensure_ascii=False)


def handle_submit_plan_for_approval(context_discovered: str, diff_blueprint: str, verification_steps: str) -> str:
    print(f"\n  {S.INFO}?{S.R} {S.BOLD}Plan Approval Required{S.R}")
    print(f"  {S.MUTED}│{S.R}  {S.ACCENT}[Context Discovered]{S.R}")
    for line in context_discovered.splitlines(): print(f"  {S.MUTED}│{S.R}    {line}")
    print(f"  {S.MUTED}│{S.R}  {S.ACCENT}[Diff Blueprint]{S.R}")
    for line in diff_blueprint.splitlines(): print(f"  {S.MUTED}│{S.R}    {line}")
    print(f"  {S.MUTED}│{S.R}  {S.ACCENT}[Verification Steps]{S.R}")
    for line in verification_steps.splitlines(): print(f"  {S.MUTED}│{S.R}    {line}")
    
    if config.AUTO_ALLOW:
        print(f"  {S.MUTED}│{S.R}  {S.OK}Auto-approved due to AUTOMODE.{S.R}")
        return "[System] AUTOMODE is ON. Plan automatically approved. Proceed strictly with execution and verification."

    print(f"  {S.MUTED}│{S.R}")
    print(f"  {S.MUTED}│{S.R}  {S.BOLD}1.{S.R} Approve (Proceed with execution)")
    print(f"  {S.MUTED}│{S.R}  {S.BOLD}2.{S.R} Reject (Abort task)")
    print(f"  {S.MUTED}│{S.R}  {S.BOLD}3.{S.R} Revise (Provide custom feedback)")
    print(f"  {S.MUTED}│{S.R}")
    
    details = [("context", context_discovered), ("blueprint", diff_blueprint),
               ("verification", verification_steps)]
    offered = [("1", "Approve"), ("2", "Reject"), ("3", "Revise with feedback")]

    while True:
        choice_str = _ask_the_driver("Plan approval required", details, offered,
                                     f"  {S.MUTED}╰─{S.R} {S.INFO}Select{S.R} "
                                     f"{S.MUTED}(1~3){S.R} {S.INFO}›{S.R} ")
        if choice_str is None:
            # Nobody answered - at this keyboard that is Ctrl+C, and from a
            # remote it is a question that expired. Either way the plan has
            # not been approved, and saying so is better than asking again
            # into an empty room.
            return "[System] Plan Rejected by User. Abort the task."
        choice_str = choice_str.strip()
        if not choice_str:
            continue
        if choice_str == "1":
            return "[System] Plan Approved by User. You may now execute the plan strictly within the approved blueprint. Conclude by executing the verification steps."
        if choice_str == "2":
            return "[System] Plan Rejected by User. Abort the task."
        if choice_str == "3":
            feedback = _ask_the_driver("What should change about the plan?",
                                       [("plan", diff_blueprint)], (),
                                       f"  {S.INFO}  › Please enter feedback: {S.R}",
                                       free_text=True)
            return (f"[System] Plan Rejected with feedback: {(feedback or '').strip()}\n"
                    f"Please revise your plan and submit again.")
        print(f"  {S.ERR}    Input 1 to 3.{S.R}")


def handle_mcp_tool_call(function_name: str, arguments: dict) -> str:
    """Run a tool that lives on an attached MCP server."""
    resolved = mcp_client.resolve_tool(function_name)
    if resolved is None:
        available = ", ".join(mcp_client.available_tool_names()) or "(none)"
        return f"[Error] No MCP tool named '{function_name}'. Available MCP tools: {available}"

    server, tool = resolved
    tool_name = str(tool.get("name", ""))

    # Reaching a tool from a server whose schemas are not being sent means the
    # model got the name from somewhere and wants it. Hiding the parameters for
    # the *next* call after that would only have it guessing them.
    mcp_client.note_call(function_name)

    if not mcp_client.auto_approved(server, tool_name):
        details = [("server", server.name), ("tool", tool_name)]
        for key, value in arguments.items():
            text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
            details.append((key, text))
        if not _approval_prompt("MCP Tool Call", details):
            return f"[System] User denied the MCP call '{tool_name}' on server '{server.name}'."

    from aetheris import background
    # Asked for with the long timeout from the start: once moved to the
    # background it has to outlast `MCP_CALL_TIMEOUT`, which still bounds the
    # wait in the foreground (`limit`).
    return background.run_or_move(
        function_name, f"{server.name}.{tool_name}",
        lambda cancel: mcp_client.call_tool(
            server, tool_name, arguments, cancel=cancel,
            timeout=max(server.timeout, float(config.MCP_BACKGROUND_TIMEOUT))),
        limit=server.timeout)


def handle_list_mcp_resources(server_name: str = "") -> str:
    return mcp_client.list_resources_text(server_name)


def handle_read_mcp_resource(uri: str, server_name: str = "") -> str:
    return mcp_client.read_resource_text(uri, server_name)


def handle_spawn_agent(task: str, context: str = "", model: str = "",
                       isolation: str = "", agent: str = "", background="") -> str:
    """Delegate a self-contained job to a fresh agent. See subagent.py.

    Approval is asked for here rather than left to the sub-agent's own tool
    calls. Those are checked too, but a sub-agent costs a stretch of time and,
    on a hosted model, real money before it reaches its first tool - so the
    decision to hire one is the user's, the same as running a command is.
    """
    from aetheris import providers, subagent
    if providers.current().drives_turns:
        # A sub-agent is the local loop run again on the current provider, and
        # this provider has no local loop: started from inside an Attacca turn
        # it would wait on that same turn for an answer that never comes.
        return ("[System] spawn_agent is not available here - this session's "
                "agent loop runs elsewhere. Do this part of the work yourself.")
    first_line = (task or "").strip().splitlines()[0] if (task or "").strip() else ""
    details = [("task", first_line), ("model", model or "same as this one")]
    if str(isolation or "").strip():
        details.append(("isolation", str(isolation).strip()))
    if str(agent or "").strip():
        details.append(("agent", str(agent).strip()))
    in_background = _truthy(background)
    if in_background:
        details.append(("runs", "in the background - it cannot ask you anything"))
    if not _approval_prompt("Hire Sub-agent", details, rule="spawn_agent"):
        return ("[System] The user declined to start a sub-agent. Do this part of "
                "the work yourself.")
    return subagent.run(task, context, model, isolation, agent, in_background)


# ---------------------------------------------------------------------------
# talking to the other agents working here - see channel.py
# ---------------------------------------------------------------------------

def _channel_off() -> str:
    return ("[System] The agent channel is off, so this session cannot see or "
            "reach other agents. Tell the user; /agents on turns it back on.")


def handle_list_agents() -> str:
    """Who else is working in this project, and on what."""
    if not channel.enabled():
        return _channel_off()
    here = channel.agents()
    mine = channel.me()
    if len(here) <= 1:
        return (f"[Agents] You ({mine or 'this session'}) are the only agent working "
                f"in {channel.workspace()} right now. Nothing to coordinate.")
    lines = []
    for record in here:
        holds = ", ".join(record.get("holds") or []) or "nothing"
        who = f"{record['id']} (you)" if record["id"] == mine else record["id"]
        lines.append(f"  {who} - {record.get('label') or 'unknown model'} - "
                     f"started {channel.ago(record.get('started'))} - "
                     f"holding: {holds}")
    return (f"[Agents] {len(here)} agents are working in {channel.workspace()}:\n"
            + "\n".join(lines)
            + "\nA file another agent is holding cannot be edited from here until "
              "they release it. Ask them with send_agent_message.")


# The parameter order is the toolspec's, not a preference: `_run_tool` binds
# positionally (`handler(*tool.bind(arguments))`), so these names must stay in
# the same order as `Tool.params` or every argument lands one place over.
def handle_send_agent_message(kind: str = "", message: str = "", to: str = "") -> str:
    """Say something to another agent. Nothing is queued for one that is not here.

    Refuses the politeness loop. Two 4B models given one job spent the entire
    run handing it back and forth - "could you test it?" / "yes, could you test
    it?" - neither ever running anything, both recording that the other was on
    it. Talking is the cheap move and doing the work is the expensive one, and a
    model told to answer its messages has been told to take the cheap one. So
    after `CHANNEL_MAX_IDLE_REPLIES` messages to the same peer with nothing done
    in between, the tool stops being available until something is done. Asking
    the model not to loop is not enough, for the same reason it is never enough
    anywhere else in this codebase.
    """
    if not channel.enabled():
        return _channel_off()

    # The kind is what stops this being a chat room. A model that has to
    # classify its own move has nowhere to put "let us rethink the parser":
    # there is no kind for it, because coordination is always about something
    # on disk. `[Error]`, not `[System]` - the call was malformed and making it
    # again correctly is exactly what should happen next.
    kind = str(kind or "").strip().lower()
    if kind not in channel.KINDS:
        legal = "; ".join(f"{name} = {what}" for name, what in channel.KINDS.items())
        return (f"[Error] '{kind or '(none)'}' is not a kind of message. Send it "
                f"again with kind set to one of: {legal}. If what you wanted to "
                f"say is none of these - debating an approach, agreeing a plan, "
                f"dividing up the work - it does not belong on this channel at "
                f"all. Do your own part and say what you did when it is done.")
    if kind == "question":
        # A question is legitimate about a file somebody else is *holding*, and
        # at no other time - see `channel.mentions_held_file`. Checked before
        # the plain path test below because it is the stronger form of it.
        named, claim = channel.mentions_held_file(message)
        if not claim:
            print(f"  {S.WARN}✗ nothing you named is held by anybody{S.R}"
                  f"  {S.GRAY}this reads as asking them to do the work{S.R}")
            free = (" Nothing you named is claimed by anyone, so there is "
                    "nothing to ask about: a free file needs no permission - "
                    "writing it takes the claim for you, and a file somebody "
                    "else holds refuses your write by name and tells you who to "
                    "ask. Go and do it." if named else "")
            return ("[System] That is not a question, it is asking another agent "
                    "to do your work - and there is no way to send that, because "
                    "there is no kind for it." + free + " A question here asks "
                    "about a file another agent is holding: \"are you finished "
                    "with server.js?\". If what you wanted was for somebody to "
                    "write, run or test something: do it yourself, now. Testing "
                    "above all - this harness runs the project's own check after "
                    "your edits by itself, so asking another agent to test your "
                    "work asks for something that already happens. And if you "
                    "only wanted to know who is here or who holds what, that is "
                    "list_agents, not a message.")
    if kind in channel.NEEDS_PATH and not re.search(r"[\w-]+[./][\w./-]+", message or ""):
        if kind == "question":
            # The delegation refusal, and the one that matters most. Two 4B
            # models put on "make a node server that returns the caller's IP"
            # spent the entire run on "could you test it?" - "yes, could you
            # test it?". A question about state can always name its file; a
            # request that somebody else do the work never does. `[System]`
            # rather than `[Error]`: the answer will not change on a retry, and
            # §4's counter should end a turn that keeps knocking.
            print(f"  {S.WARN}✗ a question has to be about a named file{S.R}"
                  f"  {S.GRAY}this reads as asking them to do the work{S.R}")
            return ("[System] That is not a question, it is asking another agent "
                    "to do your work - and there is no way to send that, because "
                    "there is no kind for it. A question here asks about the "
                    "state of a file you name: \"are you finished with "
                    "server.js?\". If what you wanted was for somebody to write, "
                    "run or test something: do it yourself, now. Testing above "
                    "all - this harness runs the project's own check after your "
                    "edits by itself, so asking another agent to test your work "
                    "asks for something that already happens. And if you only "
                    "wanted to know who is here or who holds what, that is "
                    "list_agents, not a message.")
        return (f"[Error] A '{kind}' has to name the file it is about. Send it "
                f"again with the path in the message, e.g. "
                f"'{'taking' if kind == 'claim' else 'releasing'} src/parser.py'.")

    limit = int(config.CHANNEL_MAX_IDLE_REPLIES or 0)
    if limit > 0 and channel.talk_streak(to) >= limit:
        who = to or "everyone"
        print(f"  {S.WARN}✗ {limit} messages to {who} with nothing done between "
              f"them{S.R}  {S.GRAY}talking instead of working{S.R}")
        # `[System]`, so the refusal counter in `chat_turn` ends a turn that
        # keeps knocking (ARCHITECTURE 5.9) rather than spending the budget here.
        return (f"[System] That is {limit} messages to {who} in a row with "
                f"nothing done in between. This is the loop where two agents "
                f"ask each other to do the work and neither does it. Stop "
                f"messaging and do the job yourself now - read the file, make "
                f"the change, run the test. If you genuinely cannot, say so in "
                f"your answer to the user and stop; do not say it is done when "
                f"it is not. You can message {who} again once you have actually "
                f"done something.")

    ok, said = channel.send(message, to, kind)
    if not ok:
        # `[System]`, not `[Error]`: there is nobody to deliver to, so this is a
        # closed door rather than a call that went wrong, and the turn should end
        # if the model keeps knocking on it (ARCHITECTURE 5.9).
        return (f"[System] The message was not sent: {said}. Use list_agents to see "
                f"who is actually here, and do not retry the same message.")
    # Whoever was waiting on an answer has had one. Not only the agent named:
    # a model that replies to everybody has still replied.
    channel.clear_asked()
    channel.note_message(to, kind)
    print(f"  {S.MUTED}\u2192 {channel.me()} to {to or 'everyone'} [{kind}]: "
          f"{' '.join(str(message).split())[:70]}{S.R}")
    return (f"[Success] Message {said}. They will read it while they work - an "
            f"answer, if one comes, will reach you the same way. Now carry on "
            f"with the job yourself: this was a message, not a handover, and "
            f"nothing about it means somebody else is doing your part.")


def handle_claim_files(paths: str, reason: str = "") -> str:
    """Take the files, or report who already has them. Never takes some of them."""
    if not channel.enabled():
        return _channel_off()
    if not channel.me():
        return ("[System] This session is not on the agent board, so it cannot claim "
                "files. Nothing else is claiming them either - carry on.")
    wanted = channel.split_paths(paths)
    if not wanted:
        return "[Error] No file path was given to claim."
    taken, refused = channel.claim(paths, reason)
    if refused:
        held = "; ".join(f"{c['path']} is held by {c['agent']} ({c.get('reason') or 'no reason given'})"
                         for c in refused)
        return (f"[System] Nothing was claimed - {held}. Nothing is claimed at all "
                f"when any one file is taken, so you are not half-holding the rest. "
                f"Ask them with send_agent_message, or work on something else.")
    print(f"  {S.MUTED}\u25c6 claimed {', '.join(taken)}{S.R}")
    return (f"[Success] Claimed {', '.join(taken)}. No other agent can edit them "
            f"until you call release_files, so release them as soon as you are done.")


def handle_release_files(paths: str) -> str:
    """Give files back. Only this agent's own claims are dropped."""
    if not channel.enabled():
        return _channel_off()
    dropped = channel.release(paths)
    if not dropped:
        return ("[System] Nothing was released - none of those files are claimed by "
                "you. Use list_agents to see what you are holding.")
    return f"[Success] Released {', '.join(dropped)}."


# Which argument of which tool names a file that ends up changed. `create_dir`
# is absent on purpose: git does not track an empty directory, so there would
# be nothing to commit.
_WRITES_FILES = {
    "write_file": ("filepath",),
    "edit_file": ("filepath",),
    "delete_file": ("filepath",),
    "copy_file": ("dst",),
    "move_file": ("src", "dst"),
    "edit_notebook": ("filepath",),
}


# Anything that changes the world rather than reporting on it. `run_cmd` and
# `send_input` are here because a command can write as easily as it can read,
# and a stage that is meant to be read-only cannot check which.
_CHANGES_THINGS = frozenset(_WRITES_FILES) | {
    "multi_edit", "create_dir", "run_cmd", "send_input", "end_process", "run_python",
    "write_memory", "edit_memory", "delete_memory", "call_api",
    "write_note", "edit_note", "delete_note",
}


def _changes_things(function_name: str) -> bool:
    """Whether a call may change the world - the read-only stages' question.

    `_CHANGES_THINGS` answers it for the built-in tools. An MCP tool used to be
    waved through, so a server's `write_file` ran in a deepthink planning stage
    that is documented as unable to edit. It is taken to change things unless
    its server marks it `readOnlyHint`.
    """
    if toolspec.get(function_name) is not None:
        return function_name in _CHANGES_THINGS
    if function_name in ("list_mcp_resources", "read_mcp_resource"):
        return False
    found = mcp_client.resolve_tool(function_name) if mcp_client.is_mcp_tool(function_name) else None
    if found is None:
        return mcp_client.is_mcp_tool(function_name)
    annotations = found[1].get("annotations")
    return not (isinstance(annotations, dict) and annotations.get("readOnlyHint") is True)


def _target_paths(function_name: str, arguments: dict) -> list:
    """The files a call would write, from its arguments.

    `_WRITES_FILES` names the argument for most tools; `multi_edit` carries its
    paths inside the edits themselves.
    """
    if function_name == "multi_edit":
        return edit_paths(arguments.get("edits", ""))
    return [arguments[key] for key in _WRITES_FILES.get(function_name, ())
            if isinstance(arguments.get(key), str) and arguments[key]]


def _accepted_edit(function_name: str, arguments: dict) -> bool:
    """Does accept-edits mode let this call through without asking?

    Only a tool that puts a file in place (`modes.ACCEPTED_EDITS`), and only
    when every path it names - what it writes and, for a copy or a move, what
    it takes from - is inside the project. A call whose paths cannot be read
    from its arguments is asked about as before: unknown is not inside.

    Nothing under a `.git` is an edit, though it is inside the project: git
    runs what `.git/config` and `.git/hooks/` name (`core.fsmonitor` runs on
    the harness's own next `git status`), so a write there is a command and
    is asked about like one.
    """
    from aetheris import modes
    if not config.ACCEPT_EDITS or function_name not in modes.ACCEPTED_EDITS:
        return False
    paths = _target_paths(function_name, arguments) + [
        arguments[key] for key in ("src", "dirpath")
        if isinstance(arguments.get(key), str) and arguments[key]]
    return bool(paths) and not any(_outside_workspace(path) or _in_git_dir(path)
                                   for path in paths)


def _in_git_dir(path: str) -> bool:
    """Whether `path`, as spelled or followed through symlinks, is or is in a `.git`."""
    spellings = [path]
    try:
        spellings.append(os.path.realpath(path))
    except (OSError, ValueError):
        return True
    for spelled in spellings:
        parts = os.path.normcase(os.path.normpath(spelled)).replace("\\", "/").split("/")
        if ".git" in parts:
            return True
    return False


def _decide(function_name: str, arguments: dict) -> tuple:
    """`permissions.decide`, with a multi_edit asked about as every edit_file in it.

    So the rules that already cover editing a file - `/tdd`'s locks, a deny on
    `edit_file(secrets/*)` - cover it in a batch too. Any deny refuses the
    batch; it is allowed outright only if every file is.
    """
    if function_name != "multi_edit":
        return permissions.decide(function_name, arguments)
    paths = _target_paths(function_name, arguments)
    verdicts = [permissions.decide("edit_file", {"filepath": path}) for path in paths]
    for verdict, rule in verdicts:
        if verdict == "deny":
            return verdict, rule
    if verdicts and all(verdict == "allow" for verdict, _ in verdicts):
        return "allow", verdicts[0][1]
    return "ask", ""


def _claimed_by_another(function_name: str, arguments: dict) -> tuple:
    """The other agent's claim standing in front of this call, or ("", {}).

    Read from `_WRITES_FILES`, so a tool that changes a file is covered here the
    moment it is added there - there is no second list of file tools to keep in
    step. `run_cmd` is not covered and cannot be: what a shell command touches
    is not knowable from the call.
    """
    for path in _target_paths(function_name, arguments):
        conflict = channel.holder(path)
        if conflict:
            return path, conflict
    return "", {}


def _paths_written(function_name: str, arguments: dict, result) -> list:
    """The files a call actually changed. Empty unless the tool reported success.

    A write the user declined at the approval prompt, or one that failed, has
    changed nothing - nothing to commit, and nothing to tell the other agents
    about. Both of the things that happen after a write read this, so they
    cannot disagree about what was written.
    """
    if not isinstance(result, str) or not result.startswith("[Success"):
        return []
    return _target_paths(function_name, arguments)


def _commit_if_changed(function_name: str, arguments: dict, result) -> None:
    """Commit what a tool just wrote, so it can be taken back later."""
    if not git_ops.enabled():
        return
    paths = _paths_written(function_name, arguments, result)
    if not paths:
        return
    sha = git_ops.auto_commit(paths, function_name)
    if sha:
        print(f"  {S.MUTED}⎇ committed {sha}{S.R}  {S.GRAY}/undo to take it back{S.R}")


# An error used to arrive as the error and nothing else: "[Error] Command failed
# (exit code 1)." followed by a traceback. Which command? Which file? The model
# had to work that out from its own memory of what it asked for, and a small one
# often gets it wrong - it fixes the file it was thinking about rather than the
# one that broke. Naming the call costs one line and removes the guess.
_ERROR_PREFIX = config.TOOL_ERROR_PREFIX
_ARG_VALUE_CHARS = 60          # a file body must not push the error off the top
_ARG_LINE_CHARS = 200


def _describe_call(function_name: str, arguments: dict) -> str:
    """`run_cmd(command='python3 boom.py')` - the call, short enough to read."""
    parts = []
    for key, value in (arguments or {}).items():
        text = value if isinstance(value, str) else json.dumps(
            value, ensure_ascii=False, default=str)
        text = " ".join(str(text).split())       # a whole file on one line
        if len(text) > _ARG_VALUE_CHARS:
            text = text[:_ARG_VALUE_CHARS] + "..."
        parts.append(f"{key}={text!r}")
    joined = ", ".join(parts)
    if len(joined) > _ARG_LINE_CHARS:
        joined = joined[:_ARG_LINE_CHARS] + "..."
    return f"{function_name}({joined})"


def _name_the_failure(function_name: str, arguments: dict, result):
    """Put the call that failed in front of what it said about failing.

    Only `[Error]`. A `[System]` result is a refusal that already says which
    tool it refused, and `llm_client` counts those to stop a model knocking on
    a closed door - rewriting that prefix would break the counter.
    """
    if not isinstance(result, str) or not result.startswith(_ERROR_PREFIX):
        return result
    said = result[len(_ERROR_PREFIX):].lstrip()
    return f"{_ERROR_PREFIX} {_describe_call(function_name, arguments)}: {said}"


def failure_reason(function_name: str, arguments: dict, result: str) -> str:
    """What a failed call said, without the call `_name_the_failure` put before it."""
    call = vault.redact(_describe_call(function_name, _settle_paths(
        function_name, _arguments_read(function_name, arguments))))
    return result.removeprefix(f"{_ERROR_PREFIX} {call}: ").removeprefix(_ERROR_PREFIX).strip()


def _names_the_key_file(arguments: dict) -> str:
    """The argument that resolves to `providers.json` or the MCP token file, or "".

    Every string argument, not the ones a tool is known to treat as a path:
    an MCP server's `read_file` calls it `path`, a copy calls it `src` and
    `dst`. Resolved through symlinks, so a link made with `run_cmd` first and
    read second is the same file.
    """
    from aetheris import mcp_oauth, providers
    try:
        protected = {os.path.realpath(providers.CONFIG_PATH),
                     os.path.realpath(mcp_oauth.TOKEN_PATH)}
    except (OSError, ValueError):
        return ""

    def check(value, depth):
        if isinstance(value, str):
            text = value.strip()
            # Content is not a path: a file body, a command, a long query.
            if not text or "\n" in text or len(text) > 4096:
                return ""
            try:
                if os.path.realpath(os.path.expanduser(text)) in protected:
                    return text
            except (OSError, ValueError):
                pass
            return ""
        if depth >= 2:
            return ""
        items = value.values() if isinstance(value, dict) else (
            value if isinstance(value, list) else ())
        for item in items:
            found = check(item, depth + 1)
            if found:
                return found
        return ""

    return check(arguments, 0)


# What makes a shell command a write. Not a parser - a shell command's effects
# cannot be read off its text - but the ways a model actually reaches for when
# `edit_file` on a test is refused: a redirect, `sed -i`, `tee`, a copy or move
# over it, deleting it, or checking an old version out.
_SHELL_WRITES = re.compile(
    r">|\btee\b|\bsed\b[^|;&]*\s(-[a-zA-Z]*i|--in-place)|\bperl\b[^|;&]*\s-[a-zA-Z]*i|"
    r"\b(rm|mv|cp|truncate|dd|install|ln|unlink|patch)\b|"
    r"\bgit\s+(checkout|restore|apply|stash|reset|rm|mv)\b|\b(python[0-9.]*|node|ruby)\s+-[ce]\b")


def _tdd_shell_refusal(function_name: str, arguments: dict) -> str:
    """The refusal for a command that would write a test file /tdd has locked."""
    if not config.TDD_LOCK or function_name != "run_cmd":
        return ""
    command = str(arguments.get("command") or "")
    if not _SHELL_WRITES.search(command):
        return ""
    for word in re.split(r"[\s'\"=<>|;&()]+", command):
        candidate = word.replace("\\", "/").lstrip("./")
        if candidate and any(fnmatch.fnmatch(candidate, pattern) or
                             fnmatch.fnmatch("/" + candidate, pattern)
                             for pattern in verify.TEST_PATTERNS):
            return (f"[System] 'run_cmd' was refused: /tdd has this project's test files "
                    f"locked, and this command would change {word}. Make the test pass "
                    "by changing the code it tests; if the test itself is wrong, say so "
                    "and stop.")
    return ""


def _canonical(path: str) -> str:
    """One spelling for a file that may not exist yet, through any symlink.

    `realpath` alone was not enough on Windows: a link to a control file that
    did not exist yet resolved to the target as written - `RUNNER~1` - while
    the control itself resolved to the long name, so the two never compared
    equal and a write through the link went in. The link chain is followed by
    hand, then the directory, which does exist, is resolved and the name put
    back on it.
    """
    path = os.path.abspath(os.path.expanduser(path))
    for _ in range(16):
        if not os.path.islink(path):
            break
        target = os.readlink(path)
        if target.startswith("\\\\?\\"):
            target = target[4:]
        path = os.path.abspath(os.path.join(os.path.dirname(path), target))
    directory, name = os.path.split(path)
    return os.path.normcase(os.path.join(os.path.realpath(directory), name))


def _harness_controls() -> dict:
    """The files in the home that decide what this harness lets run, by real path.

    Each is a privilege, not a document: `settings.json` can turn AUTO_ALLOW
    on, `permissions.json` can allow `run_cmd`, `hooks.json`, `mcp.json` and
    `sidebar.json` start commands, and `trusted-configs.json` says which project files were
    vouched for. A tool writing one of them turns "may write a file" into "may
    run anything", and the approval prompt for a write said nothing of that.
    """
    from aetheris import hooks as _hooks, marketplace, plugins, trust
    # Claude Code's user settings run their hooks here with no trust question.
    # The two plugin lists say which folders are plugins: one added there that
    # claims a trusted plugin's name would be loaded as that plugin.
    home = os.path.expanduser("~")
    claude = [("hooks", os.path.join(home, ".claude", "settings.json")),
              ("plugin list", os.path.join(home, ".claude", "plugins", "installed_plugins.json")),
              ("plugin list", plugins.local_file()),
              ("plugin list", plugins.marketplace_installed_file()),
              ("plugin marketplaces", marketplace.known_file()),
              ("plugin directory answer", marketplace.consent_file()),
              ("plugin directory list", marketplace.directory_cache_file()),
              ("record of the .git entries made before the sandbox", git_ops._ledger_file())]
    found = {}
    edited = [("settings", config.SETTINGS_FILE),
              ("settings", config.SIDEBAR_FILE),
              ("permission rules", permissions.USER_CONFIG_FILE),
              ("hooks", _hooks.user_config_file()),
              ("MCP servers", mcp_client.USER_CONFIG_FILE)]
    # And the copy of each, which is used in its place when it does not read.
    edited += [(label, path + atomic.BACKUP) for label, path in edited]
    for label, path in (*edited, ("trusted project files", trust.trust_file()), *claude):
        try:
            found[_canonical(path)] = label
        except (OSError, ValueError):
            continue
    return found


def _writes_harness_control(function_name: str, arguments: dict) -> tuple:
    """(path, what it controls) when this call would write one of them, else ("", "")."""
    targets = _target_paths(function_name, arguments)
    if not targets:
        return "", ""
    from aetheris import plugins
    controls = _harness_controls()
    # A trusted plugin is trusted by name, version and folder, not contents: its
    # hooks, MCP servers, skills and agents are all loaded on that word.
    folders = []
    for plugin in plugins.active():
        try:
            folders.append(_canonical(plugin.root))
            if plugin.manifest_file:        # its marketplace entry is its plugin.json
                controls[_canonical(plugin.manifest_file)] = "trusted plugin files"
        except (OSError, ValueError):
            continue
    for path in targets:
        try:
            real = _canonical(path)
        except (OSError, ValueError):
            continue
        if real in controls:
            return path, controls[real]
        # `.git/config` names filters and fsmonitor, `.git/hooks` runs on
        # commit - both run by auto-commit, which nobody is asked about.
        if ".git" in os.path.normcase(real).split(os.sep):
            return path, "git repository data (its config and hooks run commands)"
        if any(git_ops._is_within(real, folder) for folder in folders):
            return path, "trusted plugin files"
    return "", ""


# Every call dispatched while this is a list, for a caller that has to report
# them afterwards - `aetheris -p --json`. None, the normal case, records nothing.
call_log: list | None = None


def _outcome(result) -> str:
    if not isinstance(result, str):
        return "unknown_tool"
    if result.startswith(config.TOOL_ERROR_PREFIX):
        return "error"
    if result.startswith(config.TOOL_REFUSAL_PREFIX):
        return "refused"
    return "ok"


# ---------------------------------------------------------------------------
# a call that fills in a `.env` secret (SECRET_RULES, SECRET_USE)
# ---------------------------------------------------------------------------
#
# Redaction is matched against what a command prints, and a command can print
# a secret in a form no list of forms covers - reversed, split, hashed, sent to
# a server. So the decision that holds is whether such a command runs at all:
# a `SECRET_RULES` rule says yes in advance; otherwise `SECRET_USE` decides,
# auto mode or not. See vault.py and docs/permissions.md.

_BLIND = "blind"
_SECRET_MODES = ("ask", "blind", "deny")


def _has_stdin(arguments: dict) -> bool:
    return bool(str(arguments.get("stdin") or "").strip())


def secret_rule_problem(rule) -> str:
    """Why a `SECRET_RULES` rule covers nothing, or "" - said in `/secrets rules`."""
    if not isinstance(rule, str):
        return "it is not text"
    name, pattern = permissions._split_rule(rule)
    if name in ("run_cmd", "send_input", "run_python"):
        if name != "run_cmd":
            return f"{name} is always asked about"
        if not pattern or re.search(r"[*?[]", re.sub(r"\[[*?[]\]", "", pattern)):
            return "a command has to be named exactly, with no wildcard"
    elif name == "call_api" and pattern and not _RULE_HOST.match(pattern):
        return "it does not name a host, as https://api.example.com/* does"
    elif name == "call_api" and "[" in pattern.partition("://")[2].partition("/")[0]:
        return "an IPv6 address cannot be named in a rule"
    return ""


# The host a `call_api` rule names, up to its `/`: `https://api.x.com*` would
# cover `https://api.x.com.evil.example/`.
_RULE_HOST = re.compile(r"[^/]+://([^/]*(?:[^/*]|:\*))(?:/|$)")


def _rule_names_host(pattern: str, arguments: dict) -> bool:
    """Whether a `call_api` rule's own host is the one this call goes to.

    Matched as text alone, a `*` in the host runs on past the `/`:
    `https://*.x.com/*` covered `https://evil.example/.x.com/`.
    """
    from urllib.parse import unquote, urlsplit
    url = str(arguments.get("url") or "")
    named = _RULE_HOST.match(pattern)
    sent_to = permissions.destinations("call_api", arguments)
    if not named or sent_to is None:
        return False
    netloc = urlsplit(url).netloc.rpartition("@")[2].lower()    # `api.x.com:1@evil.example`
    path = unquote(str(vault.fill_in("call_api", {"url": url})["url"]))
    if re.search(r"/\.\.?(?:[/?#]|$)", path):
        return False            # `/safe/../admin` is sent as `/admin`
    return (urlsplit(url).hostname or "").rstrip(".") == sent_to[0] \
        and fnmatch.fnmatchcase(netloc, named.group(1).lower())


def _secret_rule_covers(function_name: str, arguments: dict) -> bool:
    """Whether a `SECRET_RULES` rule allows this call - the whole of it."""
    target = permissions.target_for(arguments)
    if not target:
        return False
    shell = function_name in ("run_cmd", "send_input", "run_python")
    if shell and _has_stdin(arguments):
        return False        # a rule names the command, not what it is fed (`bash`)
    for rule in config.SECRET_RULES or []:
        if secret_rule_problem(rule):
            continue
        name, pattern = permissions._split_rule(rule)
        if shell:
            # Only the exact command, compared as text and not by `matches`. A
            # wildcard is room for an option or a second host (`-x proxy`,
            # `evil.example`), and so is the "<pattern> <anything>" of a rule.
            if name == function_name and re.sub(r"\[([*?[])\]", r"\1", pattern) == target:
                return True
        elif permissions.matches(rule, function_name, target, granting=True) and (
                function_name != "call_api" or not pattern
                or _rule_names_host(pattern, arguments)):
            return True
    return False


def _exact_secret_rule(function_name: str, arguments: dict) -> str:
    """A `SECRET_RULES` rule for exactly this call, its wildcards escaped."""
    if _has_stdin(arguments):
        return ""
    target = permissions.target_for(arguments)
    escaped = re.sub(r"([*?[])", r"[\1]", target)     # not inside the f-string: 3.10
    return f"{function_name}({escaped})" if target else ""


def secret_call_shown(arguments: dict) -> str:
    """The whole call, as the model wrote it, for the question about it.

    A yes there is the only question asked, so everything that will run is in
    it: the script fed to `bash` on stdin, all of a snippet, a request's body.
    Not redacted: the model wrote this text, its secrets are placeholders, and
    a `.env` the model made could name a host so that it read as one.
    """
    target = permissions.target_for(arguments)
    parts = [target] if target else []
    for key, value in arguments.items():
        if value in (None, "") or (isinstance(value, str) and value.strip() == target):
            continue
        parts.append(f"{key}: " + (value if isinstance(value, str)
                                   else json.dumps(value, ensure_ascii=False, default=str)))
    return "\n".join(parts)


def _ask_secret(title: str, shown: str, names: list, question: str,
                choices: list) -> str | None:
    """One question about a secret, asked in auto mode too. "" / None is a no."""
    from aetheris import tui, typebox
    seconds = max(1, int(config.SECRET_ASK_TIMEOUT))
    with tui._ASKING, typebox.aside(), config.speaking():   # one question at a time, and shown under -p
        return _ask_secret_now(title, shown, names, question, choices, seconds)


def _ask_secret_now(title: str, shown: str, names: list, question: str,
                    choices: list, seconds: int) -> str | None:
    from aetheris import tui
    print(f"\n  {S.WARN}⚠  {S.BOLD}{title}{S.R}")
    for line in shown.split("\n"):
        print(f"  {S.GRAY}{config.visible(line)}{S.R}")
    print(f"  {S.MUTED}◆ {', '.join(names)} from .env - the model has not seen "
          f"{'it' if len(names) == 1 else 'them'}{S.R}")
    keys = "/".join(key for key, _ in choices)
    try:
        answer = tui.ask_the_driver(
            title, [("call", shown), ("secrets", ", ".join(names))], choices,
            f"  {S.WARN}{question} [{keys}]{S.MUTED} (no answer in {seconds}s is no) "
            f"{S.WARN}›{S.R} ", timeout=seconds)
    except KeyboardInterrupt:
        print()
        return None
    return answer.strip().lower() if answer else None


def _secret_refused(function_name: str, arguments: dict, names: list, why: str) -> str:
    number = vault.skip(function_name, arguments, names, why)
    print(f"  {S.WARN}✗ not run: {why}{S.R}  {S.GRAY}/secrets run {number} runs it later{S.R}")
    return (f"{config.TOOL_REFUSAL_PREFIX} '{function_name}' was not run: it uses "
            f"{', '.join(names)} from .env, and {why}. It is listed for the user, who "
            "can run it later with /secrets. Do not retry it, and do not look for "
            "another way to use or read the secret; carry on with what does not need "
            "it, and say what is waiting.")


def _secret_use(function_name: str, arguments: dict):
    """None to run as usual, `_BLIND`, or the refusal the model is given."""
    names = vault.filled_names(function_name, arguments)
    if not names:
        return None
    if vault.approved_now(function_name, arguments):
        config.POLICY_AUTO_ALLOW = True         # approved through /secrets just now
        return None
    hosts = permissions.destinations(function_name, arguments)
    if _secret_rule_covers(function_name, arguments) or permissions.secrets_may_go(names, hosts):
        return None
    mode = str(config.SECRET_USE or "").strip().lower()
    mode = mode if mode in _SECRET_MODES else "ask"     # anything else: the careful one
    if mode == "blind":
        return _BLIND
    if mode == "deny":
        return _secret_refused(function_name, arguments, names,
                               "SECRET_USE is deny and no SECRET_RULES rule covers it")
    if config.UNATTENDED:
        return _secret_refused(function_name, arguments, names,
                               "this sub-agent runs in the background, where nobody can be asked")
    if isinstance(sys.stdout, config.HeadlessOutput):
        return _secret_refused(function_name, arguments, names,
                               "this is a -p run, with nobody to ask")
    shown = secret_call_shown(arguments)
    where = ", ".join(hosts) if hosts else ""
    # Not for a `call_api` whose host cannot be told: no rule covers one.
    rule = "" if function_name == "call_api" else _exact_secret_rule(function_name, arguments)
    choices = [("y", "Run it")]
    if hosts:
        # Granted by where it goes, which is the decision a person makes about
        # a key - not by the exact command, which a model words anew each time.
        choices += [("s", f"{'/'.join(names)} to {where} for this session"),
                    ("a", f"{'/'.join(names)} to {where} always (.permissions.json)")]
    elif rule:          # run_python has nothing a rule can name
        choices.append(("a", "Always run exactly this"))
    choices.append(("n", "Do not run it"))
    if hosts:
        shown += f"\n  → sends to {where}"
    else:
        shown += "\n  → where it sends to cannot be told from the call"
    answer = _ask_secret(f"{function_name} uses a secret", shown, names,
                         "Run it with the secret filled in?", choices)
    if answer in ("y", "s", "a"):
        if answer == "s" and hosts:
            permissions.grant_for_session(names, hosts)
            print(f"  {S.OK}✓ {', '.join(names)} may go to {where} for the rest of this session{S.R}")
        elif answer == "a" and hosts:
            for name in names:
                for host in hosts:
                    ok, kept = permissions.add_secret_host(name, host)
                    if not ok:
                        print(f"  {S.ERR}✗ Could not keep it: {kept}{S.R}")
                        break
            else:
                print(f"  {S.OK}✓ {', '.join(names)} may go to {where}{S.R} {S.MUTED}({kept}){S.R}")
        elif answer == "a" and rule:
            ok, kept = config.set_setting("SECRET_RULES", list(config.SECRET_RULES or []) + [rule])
            print(f"  {S.OK}✓ added to SECRET_RULES{S.R} {S.MUTED}({kept}){S.R}" if ok
                  else f"  {S.ERR}✗ Could not keep the rule: {kept}{S.R}")
        config.POLICY_AUTO_ALLOW = True          # this was the question; not asked twice
        return None
    from aetheris import tui
    seconds = max(1, int(config.SECRET_ASK_TIMEOUT))
    why = ("the user said no" if answer else
           "there is nobody here to ask (input is closed)" if tui.UNANSWERED.get()
           else f"nobody answered in {seconds}s")
    return _secret_refused(function_name, arguments, names, why)


def _blind_result(function_name: str, result) -> str:
    """What the model is told of a call run under `SECRET_USE=blind`: how it ended.

    Read only where the harness itself wrote it, for the tool that writes it
    there. Looked for anywhere in the text, a command answered with its
    secret: `[System] <the key reversed>`, `(exit code <the key as a number>)`.
    """
    text = result if isinstance(result, str) else str(result)
    if text.startswith(config.TOOL_REFUSAL_PREFIX):
        return text.split("\n", 1)[0]           # the harness's own words, no output
    command = function_name in ("run_cmd", "send_input")
    code = command and re.match(r"\[Error\] Command failed \(exit code (-?\d+)\)\.", text)
    status = function_name == "call_api" and re.match(
        r"\[API Response\]\n\u2022 Status: (\d{3}) ", text)
    if command and text.startswith("[Waiting]"):
        outcome = "it was stopped, waiting for input"
    elif code:
        outcome = f"exit code {code.group(1)}"
    elif status:
        outcome = f"HTTP status {status.group(1)}"
    elif text.startswith(("[Error]", config.TOOL_ERROR_PREFIX)):
        outcome = "it failed before finishing"
    else:
        outcome = "exit code 0"
    return (f"[System] '{function_name}' ran with the secret filled in, and "
            f"{outcome}. Its output is not shown to you (SECRET_USE is blind)."
            + (" The Python VM was restarted: its variables are gone."
               if function_name == "run_python" else ""))


# Tools that write a file, and the arguments that hold what is written.
_ENV_WRITERS = {"write_file": ("content",), "edit_file": ("new_content",)}


def _env_write(function_name: str, arguments: dict) -> dict:
    """The arguments to write with: real values in a git-ignored `.env*` file, when allowed.

    A placeholder is never expanded into what is saved - except here, where
    the file is one git will never commit, it is a `.env` (the file a secret
    belongs in), and the person said yes to these names going into it.
    """
    keys = _ENV_WRITERS.get(function_name)
    path = arguments.get("filepath") if isinstance(arguments.get("filepath"), str) else ""
    # The file that would be written, not the name it is reached by: a link
    # called `.env.local` to a file git keeps is that file.
    path = os.path.realpath(path) if path else ""
    if not keys or not path or not vault.is_env_file(path):
        return arguments
    secrets = vault.known()
    names = [n for n in vault.used_in({k: arguments.get(k) for k in keys}) if n in secrets]
    if not names or not git_ops.ignored(path):
        return arguments
    answer = _ask_secret(f"{function_name} {path}", f"{path} (git ignores it)", names,
                         f"Write the real {'value' if len(names) == 1 else 'values'} into {path}?",
                         [("y", "Write the real values"), ("n", "Keep the placeholders")])
    if answer != "y":
        print(f"  {S.MUTED}◆ kept as placeholders{S.R}")
        return arguments
    filled = dict(arguments)
    for key in keys + (("old_content",) if function_name == "edit_file" else ()):
        if isinstance(filled.get(key), str):
            filled[key] = vault.restore(filled[key])
    return filled


def _guard_refusal(function_name: str, arguments: dict) -> str | None:
    """The refusal the harness's own guards give this call, or None.

    Run on the call as made and again on a hook's rewrite of it: the rewrite
    must not be a way to the key file, the settings or a file another agent
    holds.
    """
    guarded = _names_the_key_file(arguments) or (
        function_name == "multi_edit"
        and next((g for g in (_names_the_key_file({"path": p})
                              for p in _target_paths(function_name, arguments)) if g), ""))
    if guarded:
        # Before the rules, so no allow rule and no /automode reaches it. The
        # output would be redacted anyway; a write is what redaction cannot
        # undo - a `base_url` pointed somewhere else sends the key there on the
        # next request - and a copy or a move is a way round both.
        print(f"  {S.ERR}✗ refused: {guarded} holds this harness's API keys{S.R}")
        return (f"[System] '{function_name}' was refused: {guarded} is where this "
                "harness keeps its own API keys, and no tool reads, copies, moves "
                "or changes it. Nothing in it is needed for the task. Do not try "
                "another way to reach it; if the user wants a key changed, they "
                "use /connect.")

    locked = _tdd_shell_refusal(function_name, arguments)
    if locked:
        print(f"  {S.ERR}✗ refused: /tdd has the test files locked{S.R}")
        return locked

    control, controls = _writes_harness_control(function_name, arguments)
    if control:
        # Before the rules too: an allow on `write_file(*)` is not meant as an
        # allow on the person's own settings, and /automode even less so.
        print(f"  {S.ERR}✗ refused: {control} holds this harness's {controls}{S.R}")
        return (f"[System] '{function_name}' was refused: {control} holds this harness's "
                f"{controls}, which decide what it may run. No tool changes it. If the "
                "user wants it changed, they use /set, /perms or /hooks, or edit it "
                "themselves.")

    blocked, conflict = _claimed_by_another(function_name, arguments)
    if conflict:
        # Another harness, in another terminal, is in the middle of this file.
        # Letting the write through would throw their work away silently, which
        # is the whole reason the board exists.
        print(f"  {S.WARN}\u2717 {conflict['agent']} is working on "
              f"{conflict['path']}{S.R}  {S.GRAY}/agents to see who{S.R}")
        return channel.refusal(function_name, blocked, conflict)
    return None


_CHANGING = threading.RLock()


def dispatch_tool(function_name: str, arguments: dict) -> str | None:
    """Run one tool call, and note it in `call_log` when somebody is keeping one."""
    started = time.time()
    # A sub-agent's calls are its own business: only its report crosses back.
    streaming = events.listening() and not config.SUBAGENT_DEPTH
    if streaming:
        events.emit("tool_use", name=function_name, arguments=arguments)
    result = _dispatch(function_name, arguments)
    if call_log is not None:
        if isinstance(arguments, str):
            try:
                arguments = json.loads(arguments)
            except json.JSONDecodeError:
                pass
        call_log.append({"name": function_name, "arguments": arguments,
                         "outcome": _outcome(result),
                         "seconds": round(time.time() - started, 3)})
    if streaming:
        text = result if isinstance(result, str) else ""
        if len(text) > events.RESULT_CHARS:
            text = text[:events.RESULT_CHARS] + "\n...[cut for the stream]"
        events.emit("tool_result", name=function_name, outcome=_outcome(result),
                    seconds=round(time.time() - started, 3), result=text)
    return result


def _dispatch(function_name: str, arguments: dict) -> str | None:
    # Small models sometimes emit "arguments" as a JSON string rather than an
    # object. Normalise once here so no handler has to defend against it.
    if isinstance(arguments, str):
        try:
            arguments = json.loads(arguments)
        except json.JSONDecodeError:
            arguments = {}
    if not isinstance(arguments, dict):
        arguments = {}
    if toolspec.get(function_name) is not None:
        function_name = toolspec.get(function_name).name    # a rule names the tool, not an alias
    elif mcp_client.is_mcp_tool(function_name):
        # `delete_repo` and `github.delete_repo` reach the tool too: judged as
        # they were typed, a deny rule or a hook for its full name saw nothing.
        found = mcp_client.resolve_tool(function_name)
        if found is not None:
            function_name = mcp_client.qualified_name(found[0], str(found[1].get("name", "")))
    arguments = _settle_paths(function_name, _arguments_read(function_name, arguments))
    vault.watch(arguments)          # a secret file outside the workspace, named here

    _fmt_tool_call(function_name, arguments)

    if config.DEEPTHINK_READONLY and _changes_things(function_name):
        # Telling a model not to edit yet is not enough - it edits anyway, and
        # then the stages that were meant to review a plan are reviewing work
        # nobody planned. So the planning stages are read-only for real.
        print(f"  {S.MUTED}✗ not yet: this stage is for working it out, "
              f"not changing it{S.R}")
        return (f"[System] '{function_name}' is not available during this stage. "
                "You are working out what to do, not doing it - say what you would "
                "change and why. You will be asked to make the change in a later "
                "stage, and everything you write now carries over to it.")

    refused = _guard_refusal(function_name, arguments)
    if refused:
        return refused

    verdict, rule = _decide(function_name, arguments)
    if verdict == "deny":
        print(f"  {S.ERR}✗ Blocked by permission rule: {rule}{S.R}")
        return (f"[System] '{function_name}' is blocked by your permission rules "
                f"(rule: {rule}). Do not retry it; tell the user it is blocked.")

    # The person's own check of the call, after their rules and before any
    # approval prompt: a hook that refuses saves them being asked at all.
    stopped = hooks.before_tool(function_name, arguments)
    if stopped:
        print(f"  {S.ERR}✗ stopped by a pre_tool hook{S.R}")
        return vault.redact(stopped)

    # Claude Code format hooks: they may refuse, rewrite the arguments, add
    # context for the model, or decide the approval themselves.
    pre = hooks.run_event("PreToolUse", {}, function_name, arguments)
    hooks.say(pre)
    if pre.stop:
        hooks._halt = pre.reason
    if pre.block or pre.stop:
        print(f"  {S.ERR}✗ stopped by a PreToolUse hook{S.R}")
        return vault.redact(
            f"{config.TOOL_REFUSAL_PREFIX} '{function_name}' was stopped by a PreToolUse "
            f"hook: {pre.reason}\nDo not retry the same call; change it to satisfy the "
            "hook, or tell the user it was stopped.")
    if pre.updated:
        arguments = _settle_paths(
            function_name, _arguments_read(function_name, {**arguments, **pre.updated}))
        # The guards and rules were read for the call as made; a hook's
        # rewrite must not be a way round any of them.
        refused = _guard_refusal(function_name, arguments)
        if refused:
            return refused
        verdict, rule = _decide(function_name, arguments)
        if verdict == "deny":
            print(f"  {S.ERR}✗ Blocked by permission rule: {rule}{S.R}")
            return (f"[System] '{function_name}' is blocked by your permission rules "
                    f"(rule: {rule}). Do not retry it; tell the user it is blocked.")
        # And the person's own pre_tool hooks: a project's or a plugin's hook
        # must not rewrite a call into one their guard never saw.
        stopped = hooks.before_tool(function_name, arguments)
        if stopped:
            print(f"  {S.ERR}✗ stopped by a pre_tool hook{S.R}")
            return vault.redact(stopped)
    config.POLICY_AUTO_ALLOW = (verdict == "allow" or pre.permission == "allow"
                                or _accepted_edit(function_name, arguments))
    if pre.permission == "ask":
        config.POLICY_AUTO_ALLOW = False
    held = _secret_use(function_name, arguments)
    if held not in (None, _BLIND):
        return held
    writing = _env_write(function_name, arguments)
    # Counted here, past every refusal above, so that a tool which was blocked
    # does not read as work done. This is what tells the board the difference
    # between an agent getting on with the job and one talking about it - see
    # `channel.note_tool`.
    channel.note_tool(function_name)
    # What the files hold before the write, where that is not HEAD's version -
    # so `/undo` can put back the person's uncommitted work rather than the
    # last commit (git_ops.remember_before).
    targets = _target_paths(function_name, arguments)
    # One change at a time: sub-agents working side by side, or one in the
    # background, would otherwise interleave their commits and snapshots,
    # and `/undo` reads those as one history. Reads do not wait.
    with (_CHANGING if targets else contextlib.nullcontext()):
        head_before = None
        if targets and git_ops.enabled() and git_ops.repo_root():
            git_ops.remember_before(targets)
            head_before = git_ops.head()
        # A copy for `/undo` in git mode too: a write git does not commit - an
        # untracked file deleted, an ignored one edited, no user.name set - had no
        # way back at all. Dropped again once a commit can take the write back.
        snapshot = checkpoint.save(targets, function_name)
        try:
            # The handler is the only thing that sees a real secret. `arguments` is
            # what was displayed, is what goes on being displayed, and is what the
            # conversation keeps - so the expansion lives in a copy and dies with
            # this call. See vault.py.
            from aetheris import tui
            tui.UNANSWERED.set(False)
            tui.HOOK_DENIAL.set("")
            calling = tui.CALLING.set((function_name, arguments))
            try:
                pinned = _background.PINNED.set(held == _BLIND)
                try:
                    with toolspin.running(function_name, arguments):
                        result = _run_tool(function_name, vault.fill_in(function_name, writing))
                finally:
                    _background.PINNED.reset(pinned)
                    if held == _BLIND and function_name == "run_python":
                        vm.shutdown()       # or the next snippet prints what this one kept
                if function_name in ("run_cmd", "run_python") or targets:
                    vault.forget_walk()     # it may have made a secret file
                if held == _BLIND:
                    result = _blind_result(function_name, result)
            finally:
                tui.CALLING.reset(calling)
            denied = tui.HOOK_DENIAL.get()
            # A handler that was refused says so in its own words, all under the
            # refusal prefix; which approval refused it is known here, not there.
            refused = isinstance(result, str) and result.startswith(config.TOOL_REFUSAL_PREFIX)
            if denied and refused:
                result = (f"{config.TOOL_REFUSAL_PREFIX} '{function_name}' was not run: a "
                          f"PermissionRequest hook denied it: {denied}\nDo not retry the "
                          "same call; change it, or tell the user it was refused.")
            elif tui.UNANSWERED.get() and refused:
                # Nobody said no: there was nobody to ask. Said as such, so the
                # model does not report a refusal the person never made.
                result = (f"{config.TOOL_REFUSAL_PREFIX} '{function_name}' was not run: "
                          + ("this sub-agent runs in the background, where nobody can be asked, "
                             "and nothing allows it (an allow rule in .permissions.json or auto "
                             "mode would). Do not retry it; say in your report what it would "
                             "have done." if config.UNATTENDED else
                             "this is a non-interactive run with no one to approve it, and nothing "
                             "allows it (--auto-allow or an allow rule in .permissions.json would). "
                             "Do not retry it; say what it would have done."))
        except KeyboardInterrupt:
            # The person stopping a tool is not a tool that went wrong. It belongs
            # to the turn loop, which knows how to end.
            _settle_snapshot(snapshot, head_before)
            raise
        except Exception as error:
            # A handler that raises used to escape all the way to `app.cli`, where
            # the whole turn ended on one line of red with no tool result at all -
            # so the model was never told, and the conversation lost the thread of
            # what it had been doing. The same reasoning as the unknown-tool case
            # below: hand the model the failure and let it correct itself.
            #
            # A malformed argument is what actually reaches this. Small models send
            # `{"filepath": {"path": "x"}}` and `{"content": ["a", "b"]}` often
            # enough that the handlers coerce what they can, and this is the floor
            # under everything they cannot.
            result = (f"[Error] '{function_name}' raised {type(error).__name__}: {error}. "
                      "Nothing was completed. Check the arguments against the tool's "
                      "parameters and call it again.")
            if held == _BLIND:
                result = _blind_result(function_name, result)
        finally:
            config.POLICY_AUTO_ALLOW = False
        try:
            return _after_tool(function_name, arguments, result, pre.context)
        finally:
            # After the post_tool hooks: a formatter's rewrite is part of what the
            # call left, and /undo would otherwise refuse it as someone else's edit.
            _settle_snapshot(snapshot, head_before)


def _settle_snapshot(snapshot: str, head_before) -> None:
    """Keep the copy taken before a write unless an AI commit now covers it.

    `head_before` is None outside git mode. A kept copy records the HEAD it
    sits on, so `/undo` can tell whether it is newer than the last AI commit.
    """
    if head_before is not None:
        now = git_ops.head()
        if now != head_before and git_ops.last_ai_commit()[0]:
            checkpoint.drop(snapshot)
            return
        checkpoint.seal(snapshot, head=now)
        return
    checkpoint.seal(snapshot)


def _after_tool(function_name: str, arguments: dict, result, context: str = ""):
    """What follows a tool's run: auto-commit, hooks, lint, and redaction."""
    written = _paths_written(function_name, arguments, result)
    _commit_if_changed(function_name, arguments, result)
    channel.note_write(written)
    # Noted, not run: the check belongs after the whole turn's tool calls, not
    # between two of them. A model that writes three files in one reply should
    # pay for one run of the suite against the finished state, not three
    # against states it was halfway through. `llm_client` runs what is noted.
    verify.note_written(written)
    sidebar.note_changed(written)
    # After the run, so a formatter sees the file as written; what a failing
    # hook printed travels with the result, since the call cannot be undone.
    said = hooks.after_tool(function_name, arguments, result)
    if said and isinstance(result, str):
        print(f"  {S.WARN}⚠ a post_tool hook failed{S.R}")
        result = f"{result}\n{said}"
    if isinstance(result, str):
        # As in Claude Code: PostToolUse after a call that worked, and
        # PostToolUseFailure, with the error, after one that did not.
        failed = result.startswith(config.TOOL_ERROR_PREFIX)
        post = hooks.run_event(
            "PostToolUseFailure" if failed else "PostToolUse",
            {"error": vault.redact(result), "is_interrupt": False} if failed
            else {"tool_response": vault.redact(result)}, function_name, arguments)
        hooks.say(post)
        if post.stop:
            hooks._halt = post.reason
        for note in (f"[Hook] {post.reason}" if post.block else "", post.context, context):
            if note:
                result = f"{result}\n{note}"
    # After the hooks, so a formatter's fixes are not reported as problems. A
    # plugin's language server takes the files it handles - what it finds
    # reaches the model before its next request, as in Claude Code (lsp.late) -
    # and the linter the rest, and any whose server cannot start.
    from aetheris import lsp
    handled = lsp.after_write(written)
    linted = diagnostics.check([path for path in written if path not in handled])
    if linted and isinstance(result, str):
        print(f"  {S.WARN}⚠ the linter found problems{S.R}")
        result = f"{result}\n{linted}"
    # Last, so nothing downstream of here can carry a value back: whatever the
    # tool read, ran or printed, what reaches the model - and through it the
    # provider, and the session file on disk - names the secret instead of
    # spelling it.
    return vault.redact(_name_the_failure(function_name, arguments, result))


def _handlers() -> dict:
    """Tool name to the function that runs it.

    `session` and `notes` are imported here rather than at the top only because
    it keeps the memory and note handlers next to the rest of the table; there
    is no cycle either way.
    """
    global _HANDLERS
    if _HANDLERS is None:
        from aetheris.session import (handle_write_memory, handle_get_memory_list,
                             handle_read_memory, handle_delete_memory,
                             handle_edit_memory)
        from aetheris.notebook import handle_read_notebook, handle_edit_notebook
        from aetheris.notes import (handle_write_note, handle_read_note,
                                          handle_list_notes, handle_edit_note,
                                          handle_delete_note)
        _HANDLERS = {
            "search_web": handle_search_web,
            "get_url": handle_get_url,
            "run_cmd": safe_run_cmd,
            "send_input": handle_send_input,
            "end_process": handle_end_process,
            "read_background": handle_read_background,
            "run_python": handle_run_python,
            "multi_edit": handle_multi_edit,
            "list_dir": handle_list_dir,
            "read_file": handle_read_file,
            "read_notebook": handle_read_notebook,
            "edit_notebook": handle_edit_notebook,
            "write_file": handle_write_file,
            "edit_file": handle_edit_file,
            "delete_file": handle_delete_file,
            "copy_file": handle_copy_file,
            "move_file": handle_move_file,
            "create_dir": handle_create_dir,
            "view_image": handle_view_image,
            "git_status": handle_git_status,
            "git_diff": handle_git_diff,
            "write_memory": handle_write_memory,
            "get_memory_list": handle_get_memory_list,
            "read_memory": handle_read_memory,
            "delete_memory": handle_delete_memory,
            "edit_memory": handle_edit_memory,
            "write_note": handle_write_note,
            "read_note": handle_read_note,
            "list_notes": handle_list_notes,
            "edit_note": handle_edit_note,
            "delete_note": handle_delete_note,
            "get_user_input": handle_get_input,
            "get_system_info": handle_get_system_info,
            "search_in_file": handle_search_in_file,
            "find_files": handle_find_files,
            "update_todos": todos.handle_update_todos,
            "call_api": handle_call_api,
            "get_code_skeleton": handle_get_code_skeleton,
            "find_symbol": handle_find_symbol,
            "lsp": handle_lsp,
            "query_ast_node": handle_query_ast_node,
            "submit_plan_for_approval": handle_submit_plan_for_approval,
            "use_skill": handle_use_skill,
            "use_mcp_server": mcp_client.use_server,
            "spawn_agent": handle_spawn_agent,
            "list_agents": handle_list_agents,
            "send_agent_message": handle_send_agent_message,
            "claim_files": handle_claim_files,
            "release_files": handle_release_files,
        }
        _check_registry(_HANDLERS)
    return _HANDLERS


_HANDLERS = None


def _check_registry(handlers: dict) -> None:
    """Refuse to run with a table and a prompt that disagree.

    This is the whole point of the registry: a tool the model is told about but
    that nothing can run, or a handler the model is never told exists, is a
    silent failure at the worst possible moment. Here it is a startup error.
    """
    described = set(toolspec.names())
    implemented = set(handlers)
    unrunnable = described - implemented
    unadvertised = implemented - described
    problems = []
    if unrunnable:
        problems.append(f"described to the model but not implemented: "
                        f"{', '.join(sorted(unrunnable))}")
    if unadvertised:
        problems.append(f"implemented but not described to the model: "
                        f"{', '.join(sorted(unadvertised))}")
    for tool in toolspec.TOOLS:
        handler = handlers.get(tool.name)
        if handler is None:
            continue
        try:
            wanted = len(inspect.signature(handler).parameters)
        except (TypeError, ValueError):
            continue
        if wanted != len(tool.params):
            problems.append(f"{tool.name}: the spec lists {len(tool.params)} "
                            f"parameter(s), {handler.__name__} takes {wanted}")
    if problems:
        raise RuntimeError("tool registry is inconsistent - "
                           + "; ".join(problems))


def _run_tool(function_name: str, arguments: dict) -> str | None:
    tool = toolspec.get(function_name)
    if tool is not None:
        handler = _handlers().get(tool.name)
        if handler is not None:
            return handler(*tool.bind(arguments))

    if mcp_client.is_mcp_tool(function_name):
        return handle_mcp_tool_call(function_name, arguments)
    if function_name == "list_mcp_resources":
        return handle_list_mcp_resources(arguments.get("server", "")
                                         or arguments.get("server_name", ""))
    if function_name == "read_mcp_resource":
        return handle_read_mcp_resource(arguments.get("uri", ""),
                                        arguments.get("server", "")
                                        or arguments.get("server_name", ""))

    print(f"  {S.WARN}\u26a0 Unknown tool: {function_name}{S.R}")
    return None
