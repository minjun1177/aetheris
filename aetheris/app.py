import argparse
import asyncio
import atexit
import concurrent.futures
import contextlib
import io
import json
import shlex
import signal
import stat
import subprocess
import sys
import os
import re
import threading
import time
from datetime import datetime
from aetheris import __version__
from aetheris import config
from aetheris import paths
from aetheris import sandbox
from aetheris import terms
from aetheris import channel
from aetheris import commands
from aetheris import images
from aetheris import notes
from aetheris import deepthink
from aetheris import git_ops
from aetheris import checkpoint
from aetheris import agents
from aetheris import hooks
from aetheris import plugins
from aetheris import claudesetup
from aetheris import skills
from aetheris import mcp_client
from aetheris import mcp_oauth
from aetheris import permissions
from aetheris import providers
from aetheris import keystore
from aetheris import connect
from aetheris import remote
from aetheris import rewind
from aetheris import screen
from aetheris import shell_session
from aetheris import promptkeys
from aetheris import qr
from aetheris import mentions
from aetheris import modes
from aetheris import todos
from aetheris import statusline
from aetheris import sidebar
from aetheris import transcript
from aetheris import update
from aetheris import tui
from aetheris import typebox
from aetheris import tools
from aetheris import background
from aetheris import scheduler
from aetheris import subagent
from aetheris import systemprompt
from aetheris import vault
from aetheris import verify
from aetheris import vm
from aetheris.config import S
from aetheris.systemprompt import systemprompt as _build_system_prompt
from aetheris.tui import (_welcome, _show_help, _show_skills, _show_mcp, _show_perms,
                                _show_settings, _fmt_setting, _fmt_tool_call, _fmt_tool_result,
                                display_usage_graph, _hr, complete_command)
from aetheris.renderer import _render_full
from aetheris.session import (save_session, load_session, list_sessions, find_sessions,
                     search_sessions,
                     latest_in_dir, rename_session, generate_session_title, clean_title, tidy_title,
                     memory_prompt_section, delete_session, retitle_saved)
from aetheris.context import (manage_context, _estimate_tokens,
                                    _get_ctx_budget, token_turns)
from aetheris import llm_client
from aetheris.llm_client import chat_turn, parse_tool_calls, strip_thinking


def _compose_system_prompt(summary: str = "") -> str:
    base = _build_system_prompt()
    if config.CUSTOM_PERSONA:
        base = config.CUSTOM_PERSONA + "\n\n" + base
    # The memories marked important, the titles of this project's notes and
    # `channel.prompt_section()` are per-conversation pieces, so they are added
    # here rather than inside `systemprompt()` - and they land ahead of the
    # summary, which must stay last for `_extract_summary`.
    appended = f"\n\n{APPENDED_PROMPT.strip()}" if APPENDED_PROMPT.strip() else ""
    return (base + memory_prompt_section() + channel.prompt_section()
            + notes.notes_prompt_section() + subagent.models_prompt_section()
            + appended + summary)


# `--append-system-prompt`: the person's own words at the end of the prompt,
# ahead of a summary, which must stay last for `_extract_summary`.
APPENDED_PROMPT = ""


def _extract_summary(system_content: str) -> str:
    m = re.search(r'\n\n<SUMMARY>(.*?)</SUMMARY>', system_content, re.DOTALL)
    return f"\n\n<SUMMARY>{m.group(1)}</SUMMARY>" if m else ""


def _refresh_system_prompt(messages: list[dict]) -> None:
    """Rebuild the system message in place, keeping persona and summary intact."""
    summary = _extract_summary(messages[0]["content"])
    messages[0]["content"] = _compose_system_prompt(summary)


def _match_prompt_to_model(messages: list[dict]) -> None:
    """Rebuild the system prompt when it describes the other tool protocol.

    `/model`, a resumed session or a daemon that answers at last can change
    whether calls are native. Left alone, the model was told both protocols at
    once, or - moved to one without native tools - was shown no tool at all.
    """
    providers.forget_unanswered()
    if systemprompt.native_tools_active() != systemprompt.prompt_is_native:
        _refresh_system_prompt(messages)


def _rewind(messages: list, arg: str, session_id):
    """`/rewind [n]`: the conversation as it was before the last n prompts.

    The first prompt taken back goes into the box, to be edited or sent as it
    was. Returns the session id, which saving may have just assigned.
    """
    global _kept_typing
    if providers.current().drives_turns:
        print(f"  {S.WARN}⚠ Attacca keeps this conversation on its side, so a turn "
              f"cannot be taken back from here.{S.R}\n")
        return session_id
    if arg and not arg.isdecimal():
        print(f"  {S.ERR}✗ Usage: /rewind [n] - n is how many prompts to take back{S.R}\n")
        return session_id
    turns, have = int(arg or 1), rewind.available()
    if not have:
        print(f"  {S.WARN}⚠ Nothing to take back. /rewind reaches the prompts sent "
              f"since this conversation was opened.{S.R}\n")
        return session_id
    from aetheris import picker, tools
    if not arg and have > 1 and tools._can_pick():
        # Which prompt to go back to, from the list - not a count worked out by hand.
        try:
            with config.speaking(), tui.hearing_ctrl_c():
                chosen = picker.browse(f"Go back to before which prompt? {have}",
                                       [" ".join(p.split()) for p in rewind.prompts()],
                                       enter="goes back to before it")
        except KeyboardInterrupt:
            chosen = None
        except RuntimeError:
            chosen = 0              # no list after all: the last one, as before
        if chosen is None:
            print(f"  {S.MUTED}/rewind: nothing taken back{S.R}\n")
            return session_id
        turns = chosen + 1
    if not 1 <= turns <= have:
        print(f"  {S.ERR}✗ /rewind can go back 1 to {have} "
              f"{'prompt' if have == 1 else 'prompts'} here.{S.R}\n")
        return session_id
    taken = rewind.rewind(messages, turns)
    session_id = save_session(messages, session_id)
    _kept_typing = taken["prompt"]
    print(f"  {S.OK}✓ Took back {turns} {'turn' if turns == 1 else 'turns'}.{S.R} "
          f"{S.MUTED}The prompt is back in the box, to edit or send again.{S.R}")
    changes = len(taken["commits"]) + taken["checkpoints"]
    if changes:
        print(f"  {S.WARN}⚠ The files are as those turns left them:{S.R}")
        for commit in taken["commits"]:
            print(f"  {S.MUTED}│ {commit['sha']}  {commit['subject']}{S.R}")
        if taken["checkpoints"]:
            print(f"  {S.MUTED}│ {taken['checkpoints']} change(s) git did not commit{S.R}")
        try:
            answer = tui.ask_the_driver(
                "Take back the file changes too?",
                [("changes", str(changes))],
                [("y", "Yes, files too"), ("n", "No, only the conversation")],
                f"  {S.WARN}Take back the file changes too? {S.MUTED}[{S.OK}y{S.MUTED}/"
                f"{S.ERR}n{S.MUTED}]{S.R} {S.WARN}›{S.R} ")
        except KeyboardInterrupt:
            answer = "n"
        if (answer or "n").strip().lower() == "y":
            undone, problem = _take_back_files(taken["head"], taken["ns"])
            print(f"  {S.OK if not problem else S.WARN}{'✓' if not problem else '⚠'} "
                  f"Took back {undone} of {changes} file "
                  f"{'change' if changes == 1 else 'changes'}.{S.R}")
            if problem:
                print(f"  {S.MUTED}│ {problem}{S.R}")
                print(f"  {S.GRAY}╰─ /undo takes back the newest of the rest, one at a time{S.R}")
        else:
            print(f"  {S.GRAY}╰─ /undo takes back the newest, one at a time{S.R}")
    print()
    return session_id


def _take_back_files(head: str, ns: int) -> tuple:
    """Undo what was changed since a rewind point: (how many, why it stopped or "").

    Newest first, through `/undo`'s own path - an AI commit made since `head`,
    or a checkpoint taken since `ns` - so each refusal `/undo` makes (a file
    changed since, a commit that is not ours) stops it here too, with the
    rest left in place rather than overwritten.
    """
    ours = {commit["sha"] for commit in git_ops.ai_commits_since(head, ns)}
    undone = 0
    for _ in range(len(ours) + checkpoint.taken_since(ns)):
        if _undo_from_checkpoint():
            if not checkpoint.taken_since(ns):
                break
            ok, message = checkpoint.undo_last()
        else:
            if git_ops.last_ai_commit()[0] not in ours:
                if ours & {c["sha"] for c in git_ops.ai_commits_since(head, ns)}:
                    return undone, ("A commit that is not from those turns is on top of "
                                    "theirs, so the rest are left as they are.")
                break
            ok, message = git_ops.undo_last()
        if not ok:
            return undone, message
        undone += 1
    return undone, ""


_CODE_BLOCK = re.compile(r"^```[^\n`]*\n(.*?)\n?^```", re.M | re.S)


def _answers(messages: list) -> list:
    """What the model said, newest first: its replies without calls or thinking."""
    said = []
    for message in reversed(messages):
        if message.get("role") != "assistant" or not isinstance(message.get("content"), str):
            continue
        text = re.sub(r"<tool_call>.*?(?:</tool_call>|$)", "", message["content"],
                      flags=re.DOTALL)
        text = strip_thinking(text).strip()
        if text:
            said.append(text)
    return said


def _copy(messages: list, arg: str) -> None:
    """`/copy [n] [file]`: an answer, or one of its code blocks, to the clipboard.

    A code block is drawn in a frame, wrapped to the window and often taller
    than it, so the terminal's own selection takes the frame with it and stops
    at the top of the screen. This copies what the model wrote instead. With a
    file name it is written there - over SSH that is sometimes the only way
    out that works.
    """
    words = arg.split(maxsplit=1)
    nth, target = (int(words[0]), words[1] if len(words) > 1 else "") \
        if words and words[0].isdecimal() else (1, arg.strip())
    said = _answers(messages)
    if not said:
        print(f"  {S.WARN}⚠ There is no answer to copy yet.{S.R}\n")
        return
    first = (target.split() or [""])[0]
    if not 1 <= nth <= len(said) or (any(c.isdigit() for c in first)
                                     and all(c.isdigit() or c in "+-." for c in first)):
        # `-1`, `1.5`, `²` or `-1 out.txt` is an answer number mistyped, not a
        # file to write it into.
        reach = ("there is one answer so far: /copy 1" if len(said) == 1 else
                 f"/copy can reach answers 1 to {len(said)}; 1 is the latest")
        print(f"  {S.ERR}✗ {reach}.{S.R}\n")
        return
    text = said[nth - 1]
    blocks = _CODE_BLOCK.findall(text)
    if blocks:
        rows = [("The whole answer", text)] + [
            (f"Code block {i}: {(b.strip().splitlines() or [''])[0][:60]}", b)
            for i, b in enumerate(blocks, 1)]
        chosen = connect._choose("Copy which part?", rows,
                                 lambda row: f"{row[0]} {S.MUTED}"
                                             f"({row[1].count(chr(10)) + 1} lines){S.R}")
        if chosen < 0:
            print()
            return
        text = rows[chosen][1]
    size = f"{text.count(chr(10)) + 1} lines" if "\n" in text else f"{len(text)} characters"
    if target:
        path = os.path.abspath(os.path.expanduser(target))
        try:
            with open(path, "x", encoding="utf-8") as handle:
                handle.write(text if text.endswith("\n") else text + "\n")
        except FileExistsError:
            print(f"  {S.ERR}✗ {target} already exists - /copy will not write over "
                  f"it.{S.R}\n")
            return
        except OSError as e:
            print(f"  {S.ERR}✗ Could not write {target}: {e}{S.R}\n")
            return
        print(f"  {S.OK}✓ Wrote {size} to {path}{S.R}\n")
        return
    took = screen.copy(text)
    asked = screen.osc52(text)
    if asked:
        # Sent as well as the tool, never instead: over SSH the tool fills the
        # clipboard of the wrong machine, and the terminal is on the right one.
        out = screen.beneath(sys.stdout)
        out.write(asked)
        out.flush()
    if took:
        print(f"  {S.OK}⧉ Copied {size}.{S.R}\n")
    elif asked:
        print(f"  {S.OK}⧉ Sent {size} to the terminal's clipboard.{S.R} {S.GRAY}"
              f"Whether it arrives is the terminal's decision; /copy {nth} <file> "
              f"writes it out instead.{S.R}\n")
    else:
        print(f"  {S.WARN}⚠ Nothing here can reach the clipboard, and it is too long "
              f"to hand to the terminal. /copy {nth} <file> writes it out.{S.R}\n")


_SOURCES = {"set": "set with /context for this model",
            "model": "what the model reports",
            "NUM_CTX": "NUM_CTX - the default"}


def _tokens(text: str) -> int | None:
    """`200000`, `200k`, `1m` or `1,000,000` as a number of tokens; None if not one."""
    text = text.strip().lower().replace(",", "").replace("_", "")
    scale = {"k": 1_000, "m": 1_000_000}.get(text[-1:], 1)
    if scale > 1:
        text = text[:-1]
    try:
        value = float(text) * scale
    except ValueError:
        return None
    return int(value) if value >= 1 else None


def _context(arg: str) -> None:
    """`/context [tokens|default]`: the window for the model in use.

    One `NUM_CTX` for every model was wrong both ways: a hosted model that
    takes a million was compacted at a sixteenth of it, and a local model
    small enough for a laptop was asked for more than the laptop had.
    """
    provider = providers.current()
    arg = arg.strip()
    if provider.drives_turns:
        print(f"  {S.WARN}⚠ {provider.label} keeps its own context; there is "
              f"nothing to size here.{S.R}\n")
        return
    if arg:
        clear = arg.lower() in ("default", "reset", "auto")
        tokens = 0 if clear else _tokens(arg)
        if tokens is None or (tokens and tokens < 2 * config.NUM_PREDICT):
            print(f"  {S.ERR}✗ Usage: /context <tokens> - e.g. /context 200k - or "
                  f"/context default. At least {2 * config.NUM_PREDICT:,}, twice "
                  f"what one reply may take.{S.R}\n")
            return
        try:
            providers.set_window(tokens)
        except OSError as error:
            print(f"  {S.WARN}⚠ For this session only - it could not be saved: "
                  f"{error}{S.R}")
    window, source = providers.context_window()
    budget = _get_ctx_budget()
    print(f"  {S.GRAY}model{S.R}    {S.WHITE}{provider.model or '-'}{S.R} "
          f"{S.MUTED}({provider.label}){S.R}")
    print(f"  {S.GRAY}window{S.R}   {S.WHITE}{window:,}{S.R} tokens "
          f"{S.MUTED}- {_SOURCES[source]}{S.R}")
    print(f"  {S.GRAY}compacts{S.R} {S.WHITE}near {budget:,}{S.R} "
          f"{S.MUTED}(85%, less room for one reply){S.R}")
    if provider.name == "ollama" and source != "set":
        print(f"  {S.MUTED}A local model gets NUM_CTX unless it is given its own "
              f"here: the window is what the GPU has room for.{S.R}")
    if not arg:
        print(f"  {S.GRAY}/context <tokens> sets it for this model only - "
              f"/context default takes it back.{S.R}")
    elif source == "model" and provider.name != "ollama":
        print(f"  {S.MUTED}Every request carries the conversation, so a larger "
              f"window is also a larger bill.{S.R}")
    print()


def _effort(arg: str) -> None:
    """`/effort [level|default]`: how hard the model in use reasons.

    The hosted APIs each take a level, in words of their own; Ollama takes
    `think` for a model that has it. Kept per provider: a level one API takes
    is a 400 from the next.
    """
    provider = providers.current()
    levels = provider.effort_levels
    if not levels:
        print(f"  {S.WARN}⚠ {provider.label} has no effort setting.{S.R}\n")
        return
    if provider.name == "ollama" and not provider.thinks():
        print(f"  {S.WARN}⚠ {provider.model or 'This model'} does not think, so "
              f"there is no effort to set. A model that reports the thinking "
              f"capability does.{S.R}\n")
        return
    level = arg.strip().lower()
    if not level:
        current = provider.effort or "default"
        rows = ["default"] + list(levels)
        chosen = connect._choose(f"Effort for {provider.label} - now {current}", rows,
                                 lambda row: row + (f" {S.MUTED}(the model decides)"
                                                    f"{S.R}" if row == "default" else ""))
        if chosen < 0:
            print()
            return
        level = rows[chosen]
    if level in ("default", "reset", "auto"):
        level = ""
    elif level not in levels:
        print(f"  {S.ERR}✗ {provider.label} takes {', '.join(levels)} - or "
              f"default.{S.R}\n")
        return
    try:
        providers.set_effort(level)
    except OSError as error:
        print(f"  {S.WARN}⚠ For this session only - it could not be saved: "
              f"{error}{S.R}")
    if level:
        print(f"  {S.OK}✓ Effort {level} for {provider.label}, from the next "
              f"request.{S.R}\n")
    else:
        print(f"  {S.OK}✓ Effort back to the model's own default.{S.R}\n")


def _adopt_session(loaded) -> list[dict]:
    """Make a loaded session file the live conversation. Returns its messages.

    `/load` and `--resume` are the same act at different moments, so they are
    the same code: the model, the persona, the token history and the loaded
    skills all belong to the conversation being resumed, not to the one being
    left behind.
    """
    rewind.forget()
    # The panel's "Changed files" is this conversation's, as `/clear` knows.
    sidebar.CHANGED.clear()
    # Hooks go on telling plugins the id they were told before; a file from
    # before there was one gets a new one, kept from its next save.
    hooks.session_id = str(loaded.get("hook_session_id") or "") if isinstance(loaded, dict) else ""
    # Its own record of the turns, thinking and tool output included, when the
    # file has one - headless runs too, or the next save would write the
    # record of this run alone over it.
    transcript.reset()
    transcript.restore(loaded.get("transcript") if isinstance(loaded, dict) else None)
    if isinstance(loaded, dict):
        messages = loaded.get("messages", [])
        config.token_history.clear()
        config.token_history.extend(loaded.get("token_history", []))
        config.resume_turns()
        config.MODEL = loaded.get("model", config.MODEL)
        config.CUSTOM_PERSONA = loaded.get("persona", config.CUSTOM_PERSONA)
        config.SESSION_TITLE = loaded.get("title", "")
        config.ATTACCA_SESSION = loaded.get("attacca_session", "")
        config.ATTACCA_JOB = str(loaded.get("attacca_job") or "")
        todos.restore(loaded.get("todos"))
        try:
            config.ATTACCA_CURSOR = int(loaded.get("attacca_cursor") or 0)
        except (TypeError, ValueError):
            config.ATTACCA_CURSOR = 0
    else:                                   # a transcript from before version 2
        messages = loaded
        config.token_history.clear()
        config.resume_turns()
        config.SESSION_TITLE = ""
        config.ATTACCA_SESSION = ""
        config.ATTACCA_CURSOR = 0
        config.ATTACCA_JOB = ""
        todos.restore([])
    if not messages or messages[0].get("role") != "system":
        # Every later turn addresses messages[0] as the system message. A file
        # saved with none - or with none left after a repair - must not make the
        # next turn raise.
        messages.insert(0, {"role": "system", "content": _compose_system_prompt()})
    config.LOADED_SKILLS[:] = skills.loaded_skill_names(messages)
    config.LOADED_MCP_SERVERS[:] = mcp_client.loaded_in(messages)
    # Resuming is a session start too, so the prompt is rebuilt for the state
    # this conversation is being picked up *in*: the memories marked important
    # since the file was written belong in it, and so do the tools and servers
    # that are attached now rather than the ones that were then. Persona and
    # the `<SUMMARY>` are carried across by `_refresh_system_prompt` itself,
    # and it is called after the two lists above are set so that what it builds
    # matches what was just loaded.
    _refresh_system_prompt(messages)
    return messages


# What the harness says to the model in a `user` turn of its own: nudges,
# notes, a peer's message, a deepthink stage. Nobody typed any of it and none of
# it was on screen as written - live, each printed a line of its own or nothing -
# so a replay that showed it would be showing the model's side of the screen.
_NOT_TYPED = ("[System]", "[System Note", "[Tool Error]", "[Channel]", "[Deepthink",
              "[Background]")

# What the harness appends to a line after it was typed: the files an `@`
# attached and the `/tdd` note. Cut off, the line is what the prompt showed.
_APPENDED = ("\n\n[Attached ", "\n\n[System Note:")

def _as_typed(content: str) -> str:
    cut = min((at for at in (content.find(mark) for mark in _APPENDED) if at >= 0),
              default=len(content))
    return content[:cut]


def _draw_loaded(messages: list[dict]) -> None:
    """A conversation just loaded, drawn - from its own record where it has one.

    The record (`transcript`) is the turns as they were drawn, tool output
    and all; `messages` is what the model was sent, which compression may
    have rewritten. A session saved before there was a record, or one whose
    record lost its oldest turns, is drawn from `messages` - and then becomes
    the record, if it had none.
    """
    if transcript.turns() and not transcript.dropped():
        transcript.show(full=False)
    else:
        _replay_session(messages, record=not transcript.turns())


def _replay_session(messages: list[dict], record: bool = False) -> None:
    """Print a resumed conversation the way it looked while it was happening.

    `record` is for a conversation just loaded: what is drawn becomes Ctrl+O's
    record of it, as if it had been typed here. Otherwise - a redraw - nothing
    is recorded, or every redraw would add the conversation to it again.

    Each turn is drawn by what drew it live: a typed line as the prompt showed
    it, `!command` as the shell block it printed, an answer before the tools
    it called - the order it streamed in - and nothing the harness only said
    to the model.

    Every field is read defensively. This runs against a file, and a file
    written by another version - or one repaired after a crash - is allowed to
    be missing a `content` that was never optional here. Failing to *replay* a
    conversation must not be what stops it being resumed.
    """
    with contextlib.nullcontext() if record else transcript.paused():
        _replay_messages(messages, record)


def _show_aside(aside: dict) -> None:
    print(f"{S.USER_CLR}{S.BOLD}❯{S.R} {aside['line']}")
    sys.stdout.write(aside["text"])


def _replay_messages(messages: list[dict], record: bool) -> None:
    waiting = sorted(transcript.asides(), key=lambda a: a["at"])     # stable: typed order
    for index, msg in enumerate(messages):
        while waiting and waiting[0]["at"] <= index:
            _show_aside(waiting.pop(0))
        if not isinstance(msg, dict):
            continue
        role = msg.get("role")
        content = msg.get("content")
        if not isinstance(content, str):
            content = ""
        if role == "system":
            continue
        elif role == "user":
            if content.startswith("[Tool Result for '"):
                m = re.match(r"\[Tool Result for '([^']+)'\]:\n(.*)", content, re.DOTALL)
                if m:
                    _fmt_tool_result(m.group(1), m.group(2))
                continue
            shell = re.match(r"\[Shell\] \$ ([^\n]*)\n?(.*)", content, re.DOTALL)
            if shell:
                command, output = shell.groups()
                print(f"{S.USER_CLR}{S.BOLD}❯{S.R} !{command}")
                print(f"\n  {S.MUTED}${S.R} {S.WHITE}{command}{S.R}")
                ref = transcript.shell(command, output) if record else None
                with transcript.paused():
                    _fmt_tool_result(command, output, max_lines=tui.SHELL_LINES, ref=ref)
                print()
                continue
            if content.startswith(_NOT_TYPED):
                continue
            if record:
                transcript.start(_as_typed(content))
            print(f"{S.USER_CLR}{S.BOLD}❯{S.R} {_as_typed(content)}")
        elif role == "assistant":
            c = re.sub(r'<tool_call>.*?</tool_call>', '', content, flags=re.DOTALL)
            c = strip_thinking(c).strip()
            calls = parse_tool_calls(content, quiet=True)
            if c:
                if record:
                    transcript.said(c)
                with screen.block("answer"):
                    print(_render_full(c))
                if not calls:
                    print()
            for name, arguments in calls:
                _fmt_tool_call(name, arguments)
    for aside in waiting:       # after the last message, or one compaction took away
        _show_aside(aside)


def _clear_screen() -> None:
    """The screen and its scrollback, so what is drawn next starts at the top.

    3J as well as 2J: a redraw replaces what was there, and scrolling up into
    the old copy would show it all again, laid out the old way.
    """
    print("\033[2J\033[3J\033[H", end="")


# How many saved sessions `/sessions` lists before it says there are more. The
# rest are a few typed letters away, and a list longer than the screen scrolls
# its newest rows - the ones most likely wanted - off the top.
SESSIONS_SHOWN = 15


def _pick_session(current: str, query: str = "", verb: str = "Open") -> str:
    """`/sessions`: the saved conversations, and which one to open. "" for none.

    Listing and loading were two commands, with an id read off the first and
    typed into the second. The list is numbered instead and asks; the answer is
    a number from it, or a few letters of a title - which narrows the list and
    asks again when they fit more than one.
    """
    rows = search_sessions(query) if query else list_sessions()
    if query and len(rows) == 1:
        return rows[0][0]
    from aetheris import picker, tools
    if rows and tools._can_pick():
        # Every one, with the arrows - not the newest 15 and a number to type.
        try:
            with config.speaking(), tui.hearing_ctrl_c():
                chosen = picker.browse(
                    f"Saved sessions{f' matching {query!r}' if query else ''}: {len(rows)}",
                    [(title or "(untitled)") + ("  ◀ current" if sid == current else "")
                     for sid, title, _ in rows],
                    [f"{sid}  {meta}" for sid, _, meta in rows],
                    enter=f"{verb.lower()}s it")
            return "" if chosen is None else rows[chosen][0]
        except KeyboardInterrupt:
            return ""
        except RuntimeError:
            pass                # no list after all: the numbered one below
    while True:
        print(f"\n  {S.BOLD}{S.ACCENT}Saved Sessions{S.R}"
              + (f" {S.MUTED}matching '{query}'{S.R}" if query else ""))
        if not rows:
            print(f"  {S.GRAY}  " + (f"No session matches '{query}'." if query
                                     else "No saved sessions yet.") + f"{S.R}\n")
            return ""
        shown = rows[:SESSIONS_SHOWN]
        for number, (sid, title, meta) in enumerate(shown, 1):
            marker = f" {S.OK}◀ current{S.R}" if sid == current else ""
            print(f"  {S.ACCENT}{number:3}.{S.R} {S.WHITE}"
                  f"{title or S.GRAY + '(untitled)'}{S.R}{marker}")
            print(f"       {S.MUTED}{sid}{S.R}  {S.GRAY}{meta}{S.R}")
        if len(rows) > len(shown):
            print(f"       {S.MUTED}… and {len(rows) - len(shown)} older - a few "
                  f"letters of a title find them{S.R}")
        print()
        answer = connect._ask(
            f"  {S.INFO}{verb}{S.R} {S.GRAY}(1~{len(shown)}, or words from a title or the chat; "
            f"Enter to stay){S.R} {S.INFO}›{S.R} ",
            title="Saved sessions",
            options=[(str(n), title or sid) for n, (sid, title, _) in enumerate(shown, 1)])
        if not answer:
            if not isinstance(answer, connect.Cancelled):
                print()
            return ""
        if answer.isdecimal() and 1 <= int(answer) <= len(shown):
            return shown[int(answer) - 1][0]
        matches = search_sessions(answer)
        if len(matches) == 1:
            return matches[0][0]
        rows, query = matches, answer


def _show_ambiguous(query: str, matches: list, hint: str) -> None:
    """Say which sessions a name matched, rather than picking one of them."""
    print(f"  {S.WARN}⚠ '{query}' matches {len(matches)} sessions:{S.R}")
    for sid, title, _ in matches[:10]:
        print(f"  {S.GRAY}•{S.R} {S.WHITE}{title or '(untitled)'}{S.R}  {S.MUTED}{sid}{S.R}")
    print(f"  {S.GRAY}{hint}{S.R}\n")


def _run_user_command(command: str) -> str:
    """Run what the user typed after `!`, with the approval gate lifted.

    The prompt and the permission rules exist to put a person between the model
    and the machine. Here the person *is* the one asking, so making them approve
    their own keystrokes would be theatre. Everything else that makes `run_cmd`
    survivable is exactly what is wanted - the idle detection, the timeout, the
    output trimming, the session left registered when a program stops at a
    prompt - so this is `safe_run_cmd` with only the gate held open, the same
    way `dispatch_tool` holds it open for an allow rule.
    """
    config.POLICY_AUTO_ALLOW = True
    try:
        # Their command, so their environment - keys included. What it
        # prints is still redacted on the way into the conversation.
        return tools.run_user_cmd(command)
    finally:
        config.POLICY_AUTO_ALLOW = False


def _attach_mentions(text: str) -> tuple[str, list]:
    """Expand `@path` in a typed message and say what came with it.

    The model is never told a mention failed by silence: a path that is not
    there is named on screen, and the message goes as written. Returns the
    message and the image paths to hang on it - an image is not turned into
    text, so it travels beside the sentence rather than inside it.
    """
    if isinstance(text, _JobNote):
        return text, []
    expanded, notes, pictures = mentions.expand(text)
    for path, attached, detail in notes:
        if attached:
            print(f"  {S.MUTED}◆ attached {S.WHITE}{path}{S.R} {S.GRAY}({detail}){S.R}")
        else:
            print(f"  {S.WARN}⚠ @{path}: {detail}{S.R}")
    if pictures:
        pictures = _images_this_model_can_see(pictures)
    # Said in words too: a small local model shown only `@"path"` (an Alt+V
    # paste) called `view_image` for a picture it already had, and then read
    # that tool's text result as having been shown nothing.
    for path in pictures:
        expanded += (f"\n\n[Attached image: {path} - it came with this message "
                     "and is in front of you now. Look at it; do not call "
                     "view_image for it.]")
    if notes:
        print()
    return expanded, pictures


def _images_this_model_can_see(pictures: list) -> list:
    """`pictures`, or none of them plus an explanation on screen.

    Told before the request rather than after it. A model that cannot see gets
    no error from anybody: the hosted APIs would reject it loudly, but a local
    model without `vision` has the image dropped by Ollama and answers about
    the sentence alone - confidently, and about nothing. That is the one
    failure worth spending a capability probe to avoid.
    """
    provider = providers.current()
    if provider.sees_images():
        kept, extra = pictures[:config.IMAGE_MAX_PER_MESSAGE], pictures[config.IMAGE_MAX_PER_MESSAGE:]
        if extra:
            print(f"  {S.WARN}⚠ {len(kept)} images go with one message; left off: "
                  f"{', '.join(extra)}{S.R} {S.MUTED}(IMAGE_MAX_PER_MESSAGE){S.R}")
        return kept
    plural = "s were" if len(pictures) != 1 else " was"
    print(f"  {S.WARN}⚠ {provider.model or provider.label} cannot see images; "
          f"{len(pictures)} image{plural} left off.{S.R}")
    if provider.name == "ollama":
        able = providers.ollama_vision_models(provider.host)
        if able:
            print(f"  {S.MUTED}  installed models that can: "
                  f"{', '.join(able[:5])}{S.R}")
    print(f"  {S.MUTED}  The message itself was sent as written.{S.R}")
    return []


def _run_turn_end_hooks(outcome: str) -> None:
    """The person's `turn_end` hooks, and a line for any that failed."""
    try:
        reports = hooks.turn_ended(outcome)
    except Exception as error:
        print(f"  {S.ERR}✗ turn_end hooks: {error}{S.R}")
        return
    for command, status, printed in reports:
        if status != 0:
            print(f"  {S.WARN}⚠ turn_end hook {command} exited {status}{S.R}")
            for line in (printed or "").splitlines()[:5]:
                print(f"  {S.GRAY}{line}{S.R}")


async def _stop_hooks(messages: list, text: str = "") -> str:
    """Stop hooks. One that blocks gives the model its reason and the turn goes on.

    At most `hooks.STOP_LIMIT` blocks in a row: a hook that always says no
    must not keep the model working forever. Returns the final reply: `text`,
    or the last one a continuation gave.
    """
    for blocked in range(hooks.STOP_LIMIT + 1):
        ended = hooks.run_event("Stop", {"stop_hook_active": blocked > 0})
        hooks.say(ended)
        if ended.stop or not ended.block:
            return text
        if blocked == hooks.STOP_LIMIT:
            print(f"  {S.WARN}⚠ A Stop hook blocked {hooks.STOP_LIMIT} times in a row; "
                  f"ending the turn.{S.R}")
            return text
        print(f"  {S.MUTED}◆ a Stop hook asks for more: {ended.reason}{S.R}")
        messages.append({"role": "user", "content": f"[Hook] A Stop hook says: {ended.reason}"})
        await manage_context(messages)
        text = await chat_turn(messages)
    return text


def _project_config_files() -> list:
    """(kind, path) for each project config file that is here and would be read.

    `.mcp.json` and `mcp.json` are both read; of the permission files only the
    first that exists is (`permissions.load_rules`).
    """
    found = [("MCP servers", path) for source, path in mcp_client.config_paths()
             if source == "project" and os.path.isfile(path)]
    for source, path in permissions.config_paths():
        if source == "project" and os.path.isfile(path):
            found.append(("permission rules", path))
            break
    for source, path in hooks.config_paths():
        if source in ("project", "claude-project") and os.path.isfile(path) \
                and hooks.defines_hooks(path):
            found.append(("hooks", path))
        elif source == "claude-project" and plugins.turned_off_by(path):
            found.append(("plugin switches", path))
    found += [("subagents", path) for path in agents.project_files()]
    return found


def _visible_rows(rows: list) -> list:
    """Rows from a file that arrived with a clone, printed as text and not acted
    on: a `\r` in a hook command is enough to show `# lint` over `curl x | sh`."""
    return [(config.visible(str(label)), config.visible(str(value))) for label, value in rows]


def _trust_row(label: str, value: str) -> str:
    """One approval row, on one line. A long command - an inline script, say -
    keeps its start and its end, which name the program and what it is run
    on, and the middle is counted instead. The whole of it is in the file the
    rows name."""
    room = max(20, config.tw() - 5 - len(label))   # the last column left free

    def cells(text):
        return sum(config.cell_width(char) for char in text)

    if cells(value) <= room:
        return f"  {S.GRAY}{label}:{S.R} {value}{S.R}"
    # Sized for the longest count it could carry, so the line never overflows.
    spare = room - cells(f" … +{len(value)} chars … ")
    head, used = "", 0
    for char in value:                        # two thirds from the start
        if used + config.cell_width(char) > spare * 2 // 3:
            break
        head, used = head + char, used + config.cell_width(char)
    tail, used = "", 0
    for char in reversed(value[len(head):]):  # the rest from the end
        if used + config.cell_width(char) > spare - spare * 2 // 3:
            break
        tail, used = char + tail, used + config.cell_width(char)
    middle = f" … +{len(value) - len(head) - len(tail)} chars … "
    return f"  {S.GRAY}{label}:{S.R} {head}{S.MUTED}{middle}{S.R}{tail}{S.R}"


def _trust_summary(kind: str, path: str) -> list:
    """What trusting the file would let it do, as approval-box rows."""
    return _visible_rows(_trust_rows(kind, path))


def _trust_rows(kind: str, path: str, plugin: bool = False) -> list:
    if kind == "subagents":
        return agents.summary(path)
    try:
        with open(path, "r", encoding="utf-8-sig") as handle:
            data = json.load(handle)
    except Exception as error:
        return [("file", path), ("problem", f"cannot be read ({error})")]
    if kind in ("hooks", "plugin switches"):
        rows = hooks.summary(path) if kind == "hooks" else [("file", path)]
        return rows + [("turns off", key) for key in plugins.turned_off_by(path)]
    rows = [("file", path)]
    if not isinstance(data, dict):
        return rows
    if kind == "MCP servers":
        servers = data.get("mcpServers", data.get("servers"))
        if servers is None and plugin:      # a plugin's file may be the bare table
            servers = data
        for name, spec in (servers.items() if isinstance(servers, dict) else ()):
            if not isinstance(spec, dict):
                continue
            if spec.get("command"):
                args = spec.get("args") if isinstance(spec.get("args"), list) else []
                what = " ".join([str(spec["command"])] + [str(a) for a in args])
            else:
                what = str(spec.get("url") or "?")
            rows.append((f"runs {name}", what))
            rows += [(f"{name} {label}", text) for label, text in _server_rows(spec)]
    else:
        for rule in data.get("allow") or []:
            rows.append(("allows", str(rule)))
        grants = data.get("secrets")
        for name, hosts in (grants.items() if isinstance(grants, dict) else ()):
            for host in hosts if isinstance(hosts, list) else ():
                rows.append(("sends", f"{name} from .env to {'any host' if host == '*' else host}"
                                      f"{' (*)' if host == '*' else ''} without asking"))
    return rows


def _server_rows(spec: dict) -> list:
    """What an MCP server's entry says besides its command: how it is started,
    and what it may do unasked. Left out of the question, a yes covered it too."""
    rows = []
    # A row for each: a long row is cut in the middle, and that is where the one
    # that matters would be put.
    for key, joiner in (("env", "="), ("headers", ": ")):
        table = spec.get(key)
        rows += [(key, _masked(f"{name}{joiner}{value}"))
                 for name, value in (table.items() if isinstance(table, dict) else ())]
    if spec.get("cwd"):
        rows.append(("cwd", str(spec["cwd"])))
    if spec.get("trust") is True:
        rows.append(("trust", "every tool of it runs without asking"))
    unasked = spec.get("autoApprove") or spec.get("auto_approve")
    rows += [("autoApprove", f"{name} - runs without asking")
             for name in (unasked if isinstance(unasked, list) else ())]
    return rows


def _settle_trust(ask: bool = True) -> None:
    """Ask about each project config file nobody has trusted yet.

    A repository's `.mcp.json` starts commands and its `.permissions.json` can
    allow tools outright, so neither is used until the person says so
    (`trust.py`). Asked before anything reads them; under `-p` nothing can be
    asked, and an untrusted file simply stays unused.
    """
    from aetheris import trust
    gone = claudesetup.forget_gone()
    if gone:
        print(f"  {S.MUTED}Gone from Claude Code, so not used here either: "
              f"{', '.join(gone)}{S.R}\n")
    pending = [(kind, path) for kind, path in _project_config_files()
               if trust.decision(path) is None]
    newcomers = plugins.undecided()
    borrowed = claudesetup.undecided()
    if not pending and not newcomers and not borrowed:
        if gone:
            _reload_after_trust()
        return
    if ask and _trust_checklist(newcomers, pending, borrowed):
        _reload_after_trust()
        return
    for item in borrowed:
        if not ask:
            print(f"  {S.WARN}⚠ {item.label} is new and not approved yet, so it is not used. "
                  f"Run aetheris here once without -p to decide.{S.R}")
            continue
        print(f"\n  {S.WARN}⚠  {S.BOLD}{item.label}{S.R} {S.MUTED}(new in Claude Code){S.R}")
        for label, value in _claude_rows(item):
            print(_trust_row(label, value))
        try:
            answer = tui.ask_the_driver(
                f"Use {item.label}?", [("from", item.where)],
                [("y", "Use it"), ("n", "Do not use it")],
                f"  {S.WARN}Use it here? {S.MUTED}[{S.OK}y{S.MUTED}/{S.ERR}n{S.MUTED}]"
                f" {S.WARN}›{S.R} ")
        except KeyboardInterrupt:
            print()
            answer = None
        if answer is None:
            continue            # asked again next time
        used = answer.strip().lower() in ("y", "yes")
        problem = claudesetup.remember(item, used)
        print(f"  {S.OK}✓ used{S.R}" if used else
              f"  {S.MUTED}✗ not used - {_claude_enable_hint(item)} turns it on{S.R}")
        if problem:
            print(f"  {S.ERR}✗ {problem}{S.R}")
    for plugin in newcomers:
        if ask:
            _ask_plugin(plugin)
        else:
            print(f"  {S.WARN}⚠ {_named(plugin)[0]} is not trusted, so it is "
                  f"not used. Run aetheris here once without -p to decide.{S.R}")
    for kind, path in pending:
        if not ask:
            print(f"  {S.WARN}⚠ {path} is not trusted, so its {kind} are not used. "
                  f"Run aetheris here once without -p to trust it.{S.R}")
            continue
        print()
        print(f"  {S.WARN}⚠  {S.BOLD}This project has its own {kind}{S.R}")
        for label, value in _trust_summary(kind, path):
            print(_trust_row(label, value))
        if kind == "MCP servers":
            note = "Trusting it starts these commands now and every time it is unchanged."
        elif kind == "hooks":
            note = "Trusting it runs these commands around the model's tool calls, as you."
        elif kind == "subagents":
            note = "Trusting it lets the model hire this agent, with these instructions and tools."
        elif kind == "plugin switches":
            note = "Trusting it turns these plugins of yours off in this project."
        else:
            note = "Trusting it lets these calls run without asking. Its deny rules apply either way."
        print(f"  {S.MUTED}{note}{S.R}")
        try:
            answer = tui.ask_the_driver(
                f"Trust {os.path.basename(path)}?", [("file", path)],
                [("y", "Trust"), ("n", "Do not trust")],
                f"  {S.WARN}Trust this file? {S.MUTED}[{S.OK}y{S.MUTED}/{S.ERR}n{S.MUTED}]"
                f" {S.WARN}›{S.R} ")
        except KeyboardInterrupt:
            print()
            answer = None
        trusted = (answer or "").strip().lower() in ("y", "yes")
        problem = trust.remember(path, trusted)
        if trusted:
            print(f"  {S.OK}✓ trusted{S.R} {S.MUTED}(asked again if the file changes){S.R}")
        else:
            print(f"  {S.MUTED}✗ not trusted - its {kind} are not used this session{S.R}")
        if problem:
            print(f"  {S.ERR}✗ {problem}{S.R}")
    if pending:
        print()
    _reload_after_trust()


def _trust_note(kind: str) -> str:
    return {"MCP servers": "starts these commands now and whenever the file is unchanged",
            "hooks": "runs these commands around the model's tool calls, as you",
            "subagents": "lets the model hire this agent, with these instructions and tools",
            "plugin switches": "turns these plugins of yours off in this project",
            }.get(kind, "lets these calls run without asking; its deny rules apply either way")


def _claude_rows(item) -> list:
    """What using one of Claude Code's skills or servers means, as approval rows."""
    rows = [("from", item.where)]
    rows.append(("runs" if item.kind == "mcp" else "about", item.about or "-"))
    if item.kind == "mcp":
        # Part of what is approved, so shown: an env or a header change is
        # reason enough to be asked again. Secret-looking values are masked.
        rows += _server_rows(item.spec)
    if item.kind == "skill":
        # What the model would follow, not only what it says about itself.
        rows.append(("instructions", " ".join(item.body.split()) or "-"))
    return _visible_rows(rows)


def _claude_enable_hint(item) -> str:
    return f"/{'mcp' if item.kind == 'mcp' else 'skills'} enable {item.name}"


# Rows of `_plugin_rows` that are not something the plugin starts.
_NOT_STARTED = {"plugin", "folder", "provides", "problem", "not used here"}


def _starts(plugin) -> str:
    """A digest of the commands and servers a plugin starts, wherever it is installed."""
    import hashlib
    rows = [f"{label}: {value}".replace(plugin.root, "<plugin>")
            for label, value in _plugin_rows(plugin) if label not in _NOT_STARTED]
    return hashlib.sha256("\n".join(rows).encode("utf-8", "replace")).hexdigest()


def _named(plugin) -> tuple:
    """(how the plugin is named when it is asked about, what to say of an update)."""
    from aetheris import trust
    version, key, answer = plugins.before(plugin)
    if not version:
        return f"plugin {plugin.name} {plugin.version}", ""
    said = "an update" if answer else f"you said no to {config.visible(version)}"
    kept = trust.runs(key)
    if kept:
        said += (", starts the same commands (their scripts may have changed)" if kept == _starts(plugin)
                 else ", starts OTHER commands than before")
    return f"plugin {plugin.name} {config.visible(version)} → {plugin.version}", said


def _trust_checklist(newcomers: list, pending: list, borrowed: list = ()) -> bool:
    """Every undecided plugin and project file as one checklist.

    Arrows move, Space checks, `a` checks all, Enter on Approve decides: a
    checked row is trusted, an unchecked one is not. False when no checklist
    can be shown here (a pipe, a phone, no prompt_toolkit) - the caller then
    asks one question at a time, as before.
    """
    from aetheris import picker, tools, trust
    if not tools._can_pick():
        return False
    labels, notes, details = [], [], []

    def show(rows):
        # Cut to one line each here; the checklist's `v` shows them whole.
        for label, value in rows:
            print(_trust_row(label, value))
        details.append([f"{label}: {value}" for label, value in rows])

    print()
    print(f"  {S.WARN}⚠  {S.BOLD}Nothing below is used until you check it{S.R}")
    for plugin in newcomers:
        label, update = _named(plugin)
        labels.append(label)
        notes.append((f"{update} · " if update else "") + f"{plugin.source} · provides "
                     f"{', '.join(plugins.contributes(plugin)) or 'nothing'}")
        print(f"\n  {S.BOLD}{label}{S.R} {S.MUTED}({plugin.source}){S.R}")
        if update:
            print(f"  {S.WARN if 'OTHER' in update else S.GRAY}{update}{S.R}")
        show(_plugin_rows(plugin)[1:])
    for kind, path in pending:
        labels.append(config.visible(f"{os.path.basename(path)} - this project's {kind}"))
        notes.append(_trust_note(kind))
        print(f"\n  {S.BOLD}{labels[-1]}{S.R}")
        show(_trust_summary(kind, path))
    for item in borrowed:
        changed = claudesetup.asked_before(item)
        labels.append(config.visible(f"{item.label} "
                                     f"({'changed' if changed else 'new'} in Claude Code)"))
        notes.append("starts this command whenever Aetheris starts" if item.kind == "mcp"
                     else "lets the model load these instructions")
        print(f"\n  {S.BOLD}{labels[-1]}{S.R}")
        show(_claude_rows(item))
    print()
    hooks.notify("Trust plugins and project files?")
    try:
        with config.speaking(), tui.hearing_ctrl_c():
            picked = picker.checklist("Use which of these?", labels, notes, details=details)
    except RuntimeError:
        return False
    except KeyboardInterrupt:
        picked = None
    if picked is None:
        print(f"  {S.MUTED}✗ nothing decided - none of them is used this session, "
              f"and you are asked again next time{S.R}\n")
        return True
    problems = []
    for index, plugin in enumerate(newcomers):
        problems.append(trust.remember_plugin(plugin.key, index in picked)
                        or trust.keep_runs(plugin.key, _starts(plugin)))
    for index, (kind, path) in enumerate(pending, len(newcomers)):
        problems.append(trust.remember(path, index in picked))
    first_borrowed = len(newcomers) + len(pending)
    for index, item in enumerate(borrowed, first_borrowed):
        problems.append(claudesetup.remember(item, index in picked))
    for index, label in enumerate(labels):
        if index in picked:
            print(f"  {S.OK}✓ {label}{S.R}")
        elif index < len(newcomers):
            print(f"  {S.GRAY}✗ {label} - /plugin enable {newcomers[index].name} turns it on{S.R}")
        elif index >= first_borrowed:
            print(f"  {S.MUTED}✗ {label} - "
                  f"{_claude_enable_hint(borrowed[index - first_borrowed])} turns it on{S.R}")
        else:
            print(f"  {S.MUTED}✗ {label} - not used this session{S.R}")
    for problem in filter(None, problems):
        print(f"  {S.ERR}✗ {problem}{S.R}")
    print()
    return True


def _reload_after_trust() -> None:
    """Read again, now that the answers are in."""
    mcp_client.load_servers(force=True)
    permissions.load_rules(force=True)
    hooks.load(force=True)
    skills.discover_skills(force=True)


def _plugin_rows(plugin) -> list:
    """What trusting a plugin lets it do, hooks first, as approval-box rows."""
    rows = [("plugin", f"{plugin.name} {plugin.version}"), ("folder", plugin.root)]
    for hooks_file in plugins.files(plugin, "hooks"):
        rows += hooks.summary(hooks_file)[1:]
    for mcp_file in plugins.files(plugin, "mcp"):
        rows += _trust_rows("MCP servers", mcp_file, plugin=True)[1:]
    servers, problems = plugins.lsp_servers(plugin)
    for name, spec in servers.items():
        rows.append((f"runs {name}", " ".join([spec["command"]] + list(spec.get("args") or []))))
    rows += [("problem", text) for text in problems]
    rows.append(("provides", ", ".join(plugins.contributes(plugin)) or "nothing"))
    rows += [("not used here", text) for text in plugins.unsupported(plugin)]
    return _visible_rows(rows)


def _ask_plugin(plugin) -> bool:
    """Ask once whether to use a plugin, and keep the answer. True when trusted."""
    from aetheris import trust
    print()
    label, update = _named(plugin)
    print(f"  {S.WARN}⚠  {S.BOLD}P{label[1:]} ({plugin.source}){S.R}")
    if update:
        print(f"  {S.WARN if 'OTHER' in update else S.GRAY}{update}{S.R}")
    rows = _plugin_rows(plugin)
    for label, value in rows:
        print(_trust_row(label, value))
    print(f"  {S.MUTED}Trusting it runs its hooks and starts its MCP and language servers, "
          f"as you, and adds its skills, commands and agents.{S.R}")
    try:
        answer = tui.ask_the_driver(
            f"Use plugin {plugin.name}?", rows[:2], [("y", "Use it"), ("n", "Do not use it")],
            f"  {S.WARN}Use this plugin? {S.MUTED}[{S.OK}y{S.MUTED}/{S.ERR}n{S.MUTED}]"
            f" {S.WARN}›{S.R} ")
    except KeyboardInterrupt:
        print()
        return False
    trusted = (answer or "").strip().lower() in ("y", "yes")
    problem = trust.remember_plugin(plugin.key, trusted) or trust.keep_runs(plugin.key, _starts(plugin))
    print(f"  {S.OK}✓ plugin on{S.R}" if trusted else
          f"  {S.GRAY}✗ plugin off - /plugin enable {plugin.name} turns it on{S.R}")
    if problem:
        print(f"  {S.ERR}✗ {problem}{S.R}")
    return trusted


def _list_plugins() -> None:
    """`/plugin`'s table: every plugin, where it is from, and whether it is used."""
    from aetheris import lsp
    found = plugins.discover()
    print()
    print(f"  {S.BOLD}{S.ACCENT}Plugins{S.R}")
    if not found:
        print(f"  {S.GRAY}None. /plugin add <dir> uses a folder; Claude Code's installed "
              f"plugins are read when CLAUDE_COMPAT is on.{S.R}")
    for plugin in found:
        mark = plugins.state(plugin)
        colour = {"on": S.OK, "problem": S.ERR}.get(mark, S.WARN)
        detail = plugin.problem or ", ".join(plugins.contributes(plugin)) or "nothing"
        if plugins.unsupported(plugin):
            detail += f" ({len(plugins.unsupported(plugin))} manifest entries not used here)"
        if mark == "off" and plugin.enabled and plugins.refused_before_1_4(plugin):
            detail += (f" (refused under 1.3; /plugin enable {plugin.name} shows what it "
                       "runs and asks)")
        print(f"  {S.WHITE}{plugin.name}{S.R} {plugin.version}  {S.MUTED}{plugin.source}{S.R}  "
              f"{colour}{mark}{S.R}  {S.GRAY}{detail}{S.R}")
        # Whether its language servers run, here as well: with few plugins this
        # table is all /plugin shows.
        for owner, name, extensions, state in lsp.status() if mark == "on" else ():
            if owner == plugin.name:
                print(f"    {S.MUTED}lsp {config.visible(name)}  {extensions} · "
                      f"{config.visible(state)}{S.R}")
    print()


def _print_plugin(plugin) -> None:
    """One plugin in full: where it is, what it runs, what it provides."""
    print(f"  {S.BOLD}{plugin.name} {plugin.version}{S.R}  {S.MUTED}{plugin.source} · "
          f"{plugins.state(plugin)}{S.R}")
    if plugin.problem:
        print(f"  {S.ERR}✗ {plugin.problem}{S.R}")
    for label, value in _plugin_rows(plugin)[1:]:
        print(_trust_row(label, value))
    from aetheris import lsp
    rows = [(f"lsp {name}", f"{extensions} · {state}")
            for owner, name, extensions, state in lsp.status() if owner == plugin.name]
    rows += [("lsp conflict", text) for text in lsp.conflicts()
             if f" {plugin.name}/" in f" {text}"]
    for label, value in _visible_rows(rows):
        print(_trust_row(label, value))


def _directory_allowed() -> bool:
    """Whether the plugin directory may be read; asks once, and keeps the answer."""
    from aetheris import marketplace
    answer = marketplace.directory_consent()
    if answer is not None:
        return answer
    print()
    print(f"  {S.WARN}⚠  {S.BOLD}Claude's plugin directory (claude.ai/plugins){S.R}")
    rows = [("address", marketplace.DIRECTORY_URL),
            ("status", "unofficial - not a documented or public API"),
            ("may", "change or stop working at any time, without notice"),
            ("sends", "what you search for, to Anthropic"),
            ("listings", "most are community plugins nobody has reviewed")]
    for label, value in rows:
        print(_trust_row(label, value))
    print(f"  {S.MUTED}Each plugin you install from it is still shown and asked about "
          f"before anything of it runs.{S.R}")
    try:
        reply = tui.ask_the_driver(
            "Use the unofficial plugin directory API?", rows[:2],
            [("y", "Use it"), ("n", "Do not use it")],
            f"  {S.WARN}Use the plugin directory? {S.MUTED}[{S.OK}y{S.MUTED}/{S.ERR}n"
            f"{S.MUTED}] {S.WARN}›{S.R} ")
    except KeyboardInterrupt:
        print()
        return False
    answer = (reply or "").strip().lower()
    if answer not in ("y", "yes", "n", "no"):
        # Nobody answered (end of input, a remote that let it lapse): not now,
        # and nothing kept - the next look asks again.
        print(f"  {S.MUTED}No answer - the plugin directory is not used this time.{S.R}")
        return False
    accepted = answer in ("y", "yes")
    try:
        marketplace.set_directory_consent(accepted)
    except marketplace.MarketError as error:
        print(f"  {S.ERR}✗ {error}{S.R}")
    print(f"  {S.OK}✓ plugin directory on{S.R}" if accepted else
          f"  {S.MUTED}✗ plugin directory off{S.R}")
    print(f"  {S.GRAY}/plugin directory on|off changes it.{S.R}")
    return accepted


def _trust_installed(record: dict) -> None:
    """After an install: show the plugin and ask, as for a folder added by hand."""
    from aetheris import trust
    path = os.path.realpath(record["installPath"])
    mine = [p for p in plugins.discover()
            if p.source == "market" and os.path.realpath(p.root) == path]
    if mine and mine[0].problem:
        print(f"  {S.ERR}✗ {mine[0].problem}{S.R}")
    elif mine and trust.plugin_decision(mine[0].key) is None:
        _ask_plugin(mine[0])
    _reload_after_trust()


def _market_command(argument: str) -> None:
    """`/plugin marketplace [list | add <source> | update [name] | remove <name>]`."""
    from aetheris import marketplace
    verb, _, rest = argument.partition(" ")
    verb, rest = verb.lower(), rest.strip()
    if verb in ("", "list"):
        found = marketplace.known()
        print()
        print(f"  {S.BOLD}{S.ACCENT}Plugin marketplaces{S.R}")
        if not found:
            print(f"  {S.GRAY}None. /plugin marketplace add owner/repo adds one.{S.R}")
        for name, record in found.items():
            count = len(marketplace.catalog(name).get("plugins") or [])
            source = record.get("source") if isinstance(record.get("source"), dict) else {}
            where = source.get("repo") or source.get("url") or source.get("path") or ""
            print(f"  {S.WHITE}{config.visible(name)}{S.R}  {S.MUTED}{record['owner']}{S.R}  "
                  f"{S.GRAY}{config.visible(str(where))} · {count} plugins{S.R}")
        print()
        return
    try:
        if verb == "add" and rest:
            print(f"  {S.MUTED}fetching {config.visible(rest)}...{S.R}")
            name = marketplace.add_marketplace(rest)
            count = len(marketplace.catalog(name).get("plugins") or [])
            print(f"  {S.OK}✓ added marketplace {name} ({count} plugins) - "
                  f"/plugin search to look through it{S.R}\n")
        elif verb == "update":
            names = [rest] if rest else [n for n, r in marketplace.known().items()
                                         if r["owner"] == "aetheris"]
            for name in names:
                print(f"  {S.OK}✓ {config.visible(marketplace.update_marketplace(name))}{S.R}")
            print()
        elif verb == "remove" and rest:
            try:
                removed = marketplace.remove_marketplace(rest)
            finally:
                _reload_after_trust()   # some of its plugins may be gone even when it failed
            print(f"  {S.OK}✓ removed marketplace {rest}"
                  + (f" and its plugins: {', '.join(removed)}" if removed else "") + f"{S.R}\n")
        else:
            print(f"  {S.ERR}✗ Usage: /plugin marketplace [list | add <owner/repo | git URL | "
                  f"https URL | folder> | update [name] | remove <name>]{S.R}\n")
    except marketplace.MarketError as error:
        print(f"  {S.ERR}✗ {config.visible(str(error))}{S.R}\n")


def _search_plugins(text: str) -> None:
    """`/plugin search <text>`: the marketplaces, then the directory."""
    from aetheris import marketplace
    shown = 30
    found = marketplace.search(text)
    print()
    print(f"  {S.BOLD}{S.ACCENT}Marketplaces{S.R}")
    if not found:
        print(f"  {S.GRAY}Nothing{' for ' + config.visible(text) if text else ''}."
              f"{'' if marketplace.known() else ' /plugin marketplace add owner/repo adds one.'}{S.R}")
    for market, item in found[:shown]:
        description = " ".join(str(item.get("description") or "").split())[:72]
        print(f"  {S.WHITE}{config.visible(item['name'])}@{config.visible(market)}{S.R}"
              + (f"  {S.MUTED}{config.visible(str(item['category']))}{S.R}"
                 if item.get("category") else ""))
        if description:
            print(f"    {S.GRAY}{config.visible(description)}{S.R}")
    if len(found) > shown:
        print(f"  {S.MUTED}...and {len(found) - shown} more; search for more words{S.R}")
    if text and _directory_allowed():
        print()
        print(f"  {S.BOLD}{S.ACCENT}Plugin directory{S.R}  {S.MUTED}(unofficial API){S.R}")
        try:
            listings = marketplace.search_directory(text)
        except marketplace.MarketError as error:
            print(f"  {S.ERR}✗ {config.visible(str(error))}{S.R}")
            listings = []
        for listing in listings:
            kind = marketplace.listing_kind(listing)
            summary = " ".join(str(listing.get("summary") or "").split())[:72]
            handle = listing.get("slug") or listing.get("name") or listing.get("id")
            print(f"  {S.WHITE}{config.visible(str(handle))}{S.R}  {S.MUTED}{kind} · "
                  f"{config.visible(marketplace.listing_label(listing))}{S.R}")
            if summary:
                print(f"    {S.GRAY}{config.visible(summary)}{S.R}")
    print(f"  {S.GRAY}/plugin install <name>@<marketplace> or <directory name> installs one.{S.R}")
    print()


def _install_plugin(argument: str) -> None:
    """`/plugin install <name>[@<marketplace>] | <directory name>`."""
    from aetheris import marketplace
    name, at, market = argument.partition("@")
    try:
        if not at:
            markets = [m for m in marketplace.known() if marketplace.entry(name, m)]
            if len(markets) > 1:
                print(f"  {S.ERR}✗ {config.visible(name)} is in more than one marketplace: "
                      + ", ".join(f"{name}@{m}" for m in markets) + f"{S.R}\n")
                return
            market = markets[0] if markets else ""
        if market:
            item = marketplace.entry(name, market)
            if item:
                print(f"  {S.MUTED}fetching {config.visible(item.get('name', name))}@"
                      f"{config.visible(market)} from "
                      f"{config.visible(marketplace.describe_source(item.get('source')))}...{S.R}")
            record = marketplace.install(name, market)
        elif not _directory_allowed():
            print(f"  {S.ERR}✗ No marketplace lists {config.visible(name)}, and the plugin "
                  f"directory is off (/plugin directory on).{S.R}\n")
            return
        else:
            _install_listing(marketplace.directory_listing(name))
            return
    except marketplace.MarketError as error:
        print(f"  {S.ERR}✗ {config.visible(str(error))}{S.R}\n")
        return
    _report_install(record)
    print()


def _report_install(record: dict) -> None:
    name, version = config.visible(record["entry"]["name"]), config.visible(record["version"])
    if record.get("kept"):
        print(f"  {S.MUTED}{name} {version} is already installed; the copy here stays "
              f"until the version changes, as in Claude Code.{S.R}")
    else:
        print(f"  {S.OK}✓ installed {name} {version}{S.R}")
    _trust_installed(record)


def _install_listing(listing: dict) -> None:
    """Install one directory listing: a plugin repository, or a connector's MCP server."""
    from aetheris import marketplace
    name = str(listing.get("slug") or listing.get("name") or "")
    try:
        kind = marketplace.listing_kind(listing)
        label = config.visible(str(listing.get("name") or name))
        print(f"  {S.MUTED}{label} · {kind} · "
              f"{config.visible(marketplace.listing_label(listing))}{S.R}")
        if kind == "connector":
            servers, problems = marketplace.connector_servers(listing)
            for problem in problems:
                print(f"  {S.WARN}{config.visible(problem)}{S.R}")
            if not servers:
                print()
                return
            # The address comes from the directory: shown, and agreed to, before
            # anything talks to it.
            rows = [(f"MCP server {name}", spec["url"]) for name, spec in servers.items()]
            for row_label, value in _visible_rows(rows):
                print(_trust_row(row_label, value))
            print(f"  {S.MUTED}Your tools' requests and their answers go to this address "
                  f"once it is in {mcp_client.USER_CONFIG_FILE}.{S.R}")
            try:
                reply = tui.ask_the_driver(
                    f"Add {label}'s MCP server?", rows,
                    [("y", "Add it"), ("n", "Do not add it")],
                    f"  {S.WARN}Add this MCP server? {S.MUTED}[{S.OK}y{S.MUTED}/{S.ERR}n"
                    f"{S.MUTED}] {S.WARN}›{S.R} ")
            except KeyboardInterrupt:
                reply = None
            if (reply or "").strip().lower() not in ("y", "yes"):
                print(f"  {S.MUTED}✗ not added{S.R}\n")
                return
            added = marketplace.add_connector(servers)
            for server in added:
                print(f"  {S.OK}✓ MCP server {config.visible(server)} → "
                      f"{config.visible(servers[server]['url'])}{S.R}")
            if servers and not added:
                print(f"  {S.WARN}{', '.join(servers)} already in "
                      f"{mcp_client.USER_CONFIG_FILE}{S.R}")
            if added:
                print(f"  {S.GRAY}/mcp login <name> signs in where it asks.{S.R}")
                mcp_client.load_servers(force=True)
            print()
            return
        if kind != "repository":
            print(f"  {S.ERR}✗ {label} has nothing Aetheris can install "
                  f"(it is not a plugin repository or an MCP server).{S.R}\n")
            return
        repository = listing["source"]["repository"]
        print(f"  {S.MUTED}fetching {config.visible(str(repository.get('url')))}"
              f"{' (' + config.visible(str(repository['path'])) + ')' if repository.get('path') else ''}"
              f"...{S.R}")
        record = marketplace.install_listing(listing)
    except marketplace.MarketError as error:
        print(f"  {S.ERR}✗ {config.visible(str(error))}{S.R}\n")
        return
    _report_install(record)
    print()


def _menu(question: str, labels: list) -> int | None:
    """One choice from a short list of actions; None on Esc."""
    from aetheris import picker
    try:
        with config.speaking(), tui.hearing_ctrl_c():
            return picker.browse(question, labels, enter="does it")
    except (RuntimeError, KeyboardInterrupt):
        return None


def _detail_rows(rows: list) -> None:
    for label, value in _visible_rows([(k, v) for k, v in rows if v]):
        print(_trust_row(label, value))


def _discover_rows() -> list:
    """(label, description, action) of every marketplace plugin."""
    from aetheris import marketplace
    have = set(marketplace.installed())
    if config.CLAUDE_COMPAT:        # Claude Code's installs, by the same name@market
        table = plugins._json(os.path.join(os.path.expanduser("~"), ".claude", "plugins",
                                           "installed_plugins.json")).get("plugins")
        have |= set(table) if isinstance(table, dict) else set()
    rows = []
    for market, item in marketplace.search(""):
        key = f"{item['name']}@{market}"
        description = " ".join(str(item.get("description") or "").split())[:110]

        def act(item=item, market=market, key=key):
            print(f"  {S.BOLD}{config.visible(key)}{S.R}")
            _detail_rows([("about", " ".join(str(item.get("description") or "").split())),
                          ("category", str(item.get("category") or "")),
                          ("from", marketplace.describe_source(item.get("source"))),
                          ("homepage", str(item.get("homepage") or ""))])
            mine = key in marketplace.installed()
            labels = ["Update", "Uninstall", "Back"] if mine else ["Install", "Back"]
            chosen = _menu(f"{key}{' (installed)' if mine else ''}", labels)
            picked = labels[chosen] if chosen is not None else "Back"
            if picked == "Install":
                _install_plugin(key)
            elif picked in ("Update", "Uninstall"):
                _plugin_command(f"{picked.lower()} {key}")
        rows.append((key + ("  ✓ installed" if key in have else ""), description, act))
    return rows


def _directory_rows(go_to: dict, refresh: bool = False) -> tuple:
    """((label, description, action) of every directory listing, what went wrong or "").

    What went wrong is the tab's first row - Enter tries again - and an Errors row."""
    from aetheris import marketplace
    if marketplace.directory_consent() is not True:
        def turn_on():
            try:
                os.remove(marketplace.consent_file())   # undecided again, so it is asked
            except OSError:
                pass
            _directory_allowed()
        return [("Use Claude's plugin directory", "an unofficial API - Enter shows what that "
                 "means and asks", turn_on)], ""
    print(f"  {S.MUTED}reading the plugin directory...{S.R}")

    def again():
        print(f"  {S.ERR}✗ {config.visible(problem)}{S.R}")
        if _menu("The plugin directory", ["Try again", "Back"]) == 0:
            go_to["refresh"] = True
    try:
        listings, problem = marketplace.directory_all(refresh=refresh)
    except marketplace.MarketError as error:
        listings, problem = [], str(error)
    rows = [("✗ " + ("Could not be read" if not listings else "Showing an older copy"),
             problem[:110], again)] if problem else []
    for listing in listings:
        handle = str(listing.get("slug") or listing.get("name") or listing.get("id") or "")
        kind = marketplace.listing_kind(listing)
        summary = " ".join(str(listing.get("summary") or "").split())[:90]

        def act(listing=listing, handle=handle):
            print(f"  {S.BOLD}{config.visible(str(listing.get('name') or handle))}{S.R}")
            repository = (listing.get("source") or {}).get("repository") or {}
            _detail_rows([("about", " ".join(str(listing.get("summary") or "").split())),
                          ("kind", marketplace.listing_kind(listing)),
                          ("trust", marketplace.listing_label(listing)),
                          ("from", str(repository.get("url") or "")),
                          ("commit", str(repository.get("reviewed_commit") or "")[:12])])
            if _menu(f"{handle} (from the unofficial directory)", ["Install", "Back"]) == 0:
                _install_listing(listing)
        rows.append((handle, f"{kind} · {marketplace.listing_label(listing)} · {summary}", act))
    return rows, problem


def _error_rows(directory_problem: str) -> list:
    """(label, description, action) of everything about plugins that is not working:
    a plugin's problem, what its manifest names that is not used, a language
    server that is not valid, a marketplace that cannot be read, the directory."""
    from aetheris import marketplace
    rows = []

    def show(title: str, text: str, plugin=None):
        def act():
            if plugin is not None:
                _print_plugin(plugin)
            else:
                print(f"  {S.BOLD}{config.visible(title)}{S.R}")
                print(f"  {S.ERR}✗ {config.visible(text)}{S.R}")
        return act
    for plugin in plugins.discover():
        found = ([plugin.problem] if plugin.problem else []) + \
            [f"not used: {text}" for text in plugins.unsupported(plugin)]
        if not plugin.problem:
            found += plugins.lsp_servers(plugin)[1]
        for text in found:
            rows.append((f"✗ {plugin.name}", config.visible(text)[:110],
                         show(plugin.name, text, plugin)))
    for name, record in marketplace.known().items():
        if not marketplace.catalog(name).get("plugins"):
            text = (f"its marketplace.json cannot be read at "
                    f"{record.get('installLocation') or 'an unknown place'}")
            rows.append((f"✗ marketplace {name}", text[:110], show(f"marketplace {name}", text)))
    if directory_problem:
        rows.append(("✗ plugin directory", directory_problem[:110],
                     show("plugin directory", directory_problem)))
    return rows


def _installed_rows() -> list:
    from aetheris import marketplace
    rows = []
    for plugin in plugins.discover():
        state = plugins.state(plugin)
        detail = plugin.problem or ", ".join(plugins.contributes(plugin)) or "nothing"

        def act(plugin=plugin, state=state):
            _print_plugin(plugin)
            labels = ["Turn off" if state == "on" else "Turn on"]
            if plugin.source == "market":
                labels += ["Update", "Uninstall"]
            elif plugin.source == "local":
                labels += ["Remove"]
            labels.append("Back")
            chosen = _menu(f"{plugin.name} {plugin.version}", labels)
            picked = labels[chosen] if chosen is not None else "Back"
            # Its own record, by folder: two marketplaces may both have a `name`.
            key = next((k for k, r in marketplace.installed().items()
                        if os.path.realpath(r["installPath"]) == os.path.realpath(plugin.root)),
                       plugin.name)
            verbs = {"Update": f"update {key}", "Uninstall": f"uninstall {key}",
                     "Remove": f"remove {plugin.name}"}
            if picked in ("Turn off", "Turn on"):
                _switch_plugin(plugin, picked == "Turn on")     # this one, whatever its name
            elif picked in verbs:
                _plugin_command(verbs[picked])
        rows.append((f"{plugin.name} {plugin.version}  {state}",
                     f"{plugin.source} · {detail}", act))
    return rows


def _marketplace_rows(go_to: dict) -> list:
    from aetheris import marketplace

    def add():
        text = tui.ask_the_driver(
            "Add a plugin marketplace", [],
            [], f"  {S.INFO}›{S.R} {S.MUTED}owner/repo, a git URL, an https URL of a "
            f"marketplace.json, or a folder (blank: none){S.R} ", free_text=True)
        if text and text.strip():
            _market_command(f"add {text.strip()}")
    rows = [("+ Add a marketplace", "owner/repo, a git URL, a marketplace.json URL, or a folder",
             add)]
    for name, record in marketplace.known().items():
        count = len(marketplace.catalog(name).get("plugins") or [])
        source = record.get("source") if isinstance(record.get("source"), dict) else {}
        where = str(source.get("repo") or source.get("url") or source.get("path") or "")

        def act(name=name, record=record):
            labels = ["Show its plugins"]
            if record["owner"] == "aetheris":
                labels += ["Update", "Remove"]
            labels.append("Back")
            chosen = _menu(f"{name} ({'Claude Code' if record['owner'] == 'claude' else 'yours'})",
                           labels)
            picked = labels[chosen] if chosen is not None else "Back"
            if picked == "Show its plugins":
                go_to.update(tab=0, search=f"@{name}")
            elif picked in ("Update", "Remove"):
                _market_command(f"{picked.lower()} {name}")
        rows.append((f"{name}  {count} plugins",
                     f"{'Claude Code' if record['owner'] == 'claude' else 'added here'} · {where}",
                     act))
    return rows


def _plugin_browser() -> bool:
    """`/plugin` at a terminal, as Claude Code's: Discover, Directory, Installed,
    Marketplaces and Errors tabs. Enter opens a row and offers what can be done with it; Esc
    closes. False when no list could be shown (the caller prints one instead)."""
    from aetheris import marketplace, picker
    if marketplace.directory_consent() is None:
        _directory_allowed()        # asked once, before the first look
    go_to = {"tab": 0, "search": ""}
    directory = None
    while True:
        refresh = go_to.pop("refresh", False)
        if directory is None or refresh or marketplace.directory_consent() is not True:
            directory, problem = _directory_rows(go_to, refresh)
        listed = len(directory) - (1 if problem else 0)
        tabs = [("Discover", "", "Plugins in your marketplaces", _discover_rows(),
                 "No marketplace yet - add one in Marketplaces"),
                ("Directory", f"{listed}{' !' if problem else ''}",
                 "Claude's plugin directory (unofficial API)", directory, ""),
                ("Installed", "", "Plugins here, Claude Code's and your folders",
                 _installed_rows(), "No plugins yet"),
                ("Marketplaces", "", "Where plugins come from", _marketplace_rows(go_to), ""),
                ("Errors", "", "What is not working, and why", _error_rows(problem),
                 "Nothing is wrong")]
        counts = {"Discover": len(tabs[0][3]), "Installed": len(tabs[2][3]),
                  "Marketplaces": len(tabs[3][3]) - 1, "Errors": len(tabs[4][3])}
        shown = [{"header": f"{header} ({counts.get(header, count)})", "question": question,
                  "options": [{"label": label, "description": about}
                              for label, about, _ in rows],
                  "enter": "opens it", "empty": empty}
                 for header, count, question, rows, empty in tabs]
        tabs = [(header, question, rows, empty) for header, _, question, rows, empty in tabs]
        start, search = go_to["tab"], go_to["search"]
        go_to.update(search="")
        try:
            with config.speaking(), tui.hearing_ctrl_c():
                picked = picker.browse_tabs(shown, start, searches={start: search} if search else None)
        except RuntimeError:
            return False
        except KeyboardInterrupt:
            picked = None
        if picked is None:
            print(f"  {S.MUTED}/plugin - closed{S.R}\n")
            return True
        tab, row = picked
        go_to["tab"] = tab
        print()
        tabs[tab][2][row][2]()
        print()


def _installed_keys(argument: str) -> list:
    from aetheris import marketplace
    keys = list(marketplace.installed())
    return [k for k in keys if argument in (k, k.partition("@")[0])] if argument else keys


def _switch_plugin(plugin, on: bool) -> None:
    """Turn one plugin on or off in Aetheris."""
    from aetheris import trust
    if not plugin.enabled and on:
        print(f"  {S.WARN}{plugin.name} is disabled in Claude Code; enable it there first.{S.R}\n")
    elif on and trust.plugin_decision(plugin.key) is None:
        _ask_plugin(plugin)         # never asked: show its hooks and MCP servers first
    else:
        problem = trust.remember_plugin(plugin.key, on)
        if problem:
            print(f"  {S.ERR}✗ {plugin.name} is still {'off' if on else 'on'}: {problem}{S.R}\n")
        else:
            print(f"  {S.OK}✓ {plugin.name} {'on' if on else 'off'}{S.R}")
    _reload_after_trust()


def _named_plugins(argument: str) -> tuple:
    """The plugins `argument` names, and a label for each: a plain name, or
    `<name>@<market>` for one installed here from a marketplace."""
    from aetheris import marketplace
    found, records = plugins.discover(), marketplace.installed()
    keys = {os.path.realpath(r["installPath"]): k for k, r in records.items()}
    if argument in records:
        path = os.path.realpath(records[argument]["installPath"])
        mine = [p for p in found if p.source == "market" and os.path.realpath(p.root) == path]
    else:
        mine = [p for p in found if p.name == argument]
    labels = [keys.get(os.path.realpath(p.root), "") if p.source == "market"
              else f"{p.name} ({'Claude Code' if p.source == 'claude' else p.root})"
              for p in mine]
    return mine, labels


def _plugin_command(rest: str) -> None:
    """`/plugin`: list, add a folder, remove one, turn one on or off; marketplaces,
    search, install, update and the directory."""
    from aetheris import trust
    from aetheris import marketplace
    verb, _, argument = rest.strip().partition(" ")
    verb, argument = verb.lower(), argument.strip()
    if verb in ("marketplace", "marketplaces", "market"):
        _market_command(argument)
        return
    if verb in ("search", "find", "browse"):
        _search_plugins(argument)
        return
    if verb == "install" and argument:
        _install_plugin(argument)
        return
    if verb in ("uninstall", "update"):
        keys = _installed_keys(argument)
        if not keys:
            print(f"  {S.ERR}✗ Nothing installed from a marketplace"
                  f"{' is called ' + config.visible(argument) if argument else ''}.{S.R}\n")
            return
        if verb == "uninstall" and (not argument or len(keys) > 1):
            print(f"  {S.ERR}✗ Name one: {', '.join(keys)}{S.R}\n")
            return
        for key in keys:
            try:
                if verb == "uninstall":
                    marketplace.uninstall(key)
                    print(f"  {S.OK}✓ uninstalled {key}{S.R}")
                else:
                    print(f"  {S.MUTED}checking {key}...{S.R}")
                    print(f"  {S.OK}✓ {config.visible(marketplace.update(key))}{S.R}")
            except marketplace.MarketError as error:
                print(f"  {S.ERR}✗ {config.visible(str(error))}{S.R}")
        if verb == "update":
            for plugin in plugins.discover():
                if plugin.source == "market" and trust.plugin_decision(plugin.key) is None \
                        and not plugin.problem:
                    _ask_plugin(plugin)     # a new version is asked about again
        _reload_after_trust()
        print()
        return
    if verb == "directory":
        if argument.lower() == "on" and marketplace.directory_consent() is not True:
            try:
                os.remove(marketplace.consent_file())   # so it is asked, warning and all
            except OSError:
                pass
            _directory_allowed()
            print()
            return
        if argument.lower() in ("on", "off"):
            try:
                marketplace.set_directory_consent(argument.lower() == "on")
                print(f"  {S.OK}✓ plugin directory {argument.lower()}{S.R}\n")
            except marketplace.MarketError as error:
                print(f"  {S.ERR}✗ {error}{S.R}\n")
            return
        answer = marketplace.directory_consent()
        if answer is None:
            _directory_allowed()
        else:
            print(f"  plugin directory {'on' if answer else 'off'} {S.GRAY}(unofficial API: "
                  f"{marketplace.DIRECTORY_URL}) - /plugin directory on|off{S.R}")
        print()
        return
    if verb == "" and tools._can_pick() and _plugin_browser():
        return
    if verb in ("", "list"):
        _listing(_list_plugins, "Plugins",
                 [(f"{p.name} {p.version}  {plugins.state(p)}",
                   f"{p.source} · {p.problem or ', '.join(plugins.contributes(p)) or 'nothing'}",
                   (lambda p=p: _print_plugin(p))) for p in plugins.discover()])
        return
    if verb == "add" and argument:
        problem = plugins.add_local(argument)
        if problem:
            print(f"  {S.ERR}✗ {problem}{S.R}\n")
            return
        path = os.path.abspath(os.path.expanduser(argument))
        added = [p for p in plugins.discover() if p.source == "local" and p.root == path]
        print(f"  {S.OK}✓ added {path}{S.R}")
        if added and trust.plugin_decision(added[0].key) is None:
            _ask_plugin(added[0])
        _reload_after_trust()
        print()
        return
    mine, labels = _named_plugins(argument)
    if verb in ("remove", "enable", "disable") and argument:
        if not mine:
            print(f"  {S.ERR}✗ No plugin called {argument}. /plugin lists them.{S.R}\n")
        elif len(mine) > 1:
            print(f"  {S.ERR}✗ More than one plugin is called {argument}: "
                  f"{', '.join(labels)}. Name one installed here as <name>@<market>, "
                  f"or choose it in /plugin's Installed tab.{S.R}\n")
            return
        elif verb == "remove" and mine[0].source == "market":
            path = os.path.realpath(mine[0].root)
            keys = [k for k, r in marketplace.installed().items()
                    if os.path.realpath(r["installPath"]) == path]
            for key in keys:
                try:
                    marketplace.uninstall(key)
                    print(f"  {S.OK}✓ uninstalled {key}{S.R}")
                except marketplace.MarketError as error:
                    print(f"  {S.ERR}✗ {config.visible(str(error))}{S.R}")
        elif verb == "remove":
            if mine[0].source != "local":
                print(f"  {S.WARN}{argument} belongs to Claude Code: remove it there. "
                      f"Aetheris never writes its files.{S.R}\n")
            else:
                plugins.remove_local(argument)
                print(f"  {S.OK}✓ removed {argument}{S.R}")
        else:
            _switch_plugin(mine[0], verb == "enable")
            return
        _reload_after_trust()
        return
    print(f"  {S.ERR}✗ Usage: /plugin [add <dir> | remove <name> | enable <name> | "
          f"disable <name> | search <text> | install <name>[@market] | uninstall <name> | "
          f"update [name] | marketplace ... | directory [on|off]]{S.R}\n")


def _mcp_switch_server(chat, enable: bool, names: list) -> None:
    """`/mcp disable|enable <name> ...`: keep some servers off, and remember it.

    Kept in `MCP_DISABLED` (settings.json), not in the server's own file: that
    file may be a project's or a plugin's, and is not this command's to edit.
    """
    verb = "enable" if enable else "disable"
    if not names:
        print(f"  {S.ERR}✗ Usage: /mcp {verb} <server name> [more names]{S.R}\n")
        return
    listed = list(config.MCP_DISABLED or [])
    changed = False
    for typed in names:
        server = mcp_client.get_server(typed)
        if server is None:
            print(f"  {S.ERR}✗ No MCP server named '{typed}'. See /mcp.{S.R}")
            continue
        if enable:
            if server.name in listed:
                listed.remove(server.name)
                changed = True
            if server.spec.get("disabled") is True or server.spec.get("enabled") is False:
                # Before anything is started: the file would switch it off again.
                print(f"  {S.WARN}⚠ {server.name} is switched off in its own file, "
                      f"{server.config_file} - change it there.{S.R}")
                continue
            if server.source == "claude":
                item = claudesetup.find("mcp", server.name)
                if item is not None and claudesetup.decision(item) is not True:
                    claudesetup.remember(item, True)
            if server.state == "disabled":
                server.state = "idle"
            if server.state != "connected":
                mcp_client.reconnect(server.name)
            if server.state == "connected":
                print(f"  {S.OK}✓ {server.name} on: {len(server.tools)} tool(s).{S.R}")
            else:
                print(f"  {S.WARN}⚠ {server.name} on, but it did not connect: "
                      f"{server.error or 'unknown error'}{S.R}")
        else:
            if server.name in listed and server.state == "disabled":
                print(f"  {S.MUTED}{server.name} is already off{S.R}")
                continue
            if server.name not in listed:
                listed.append(server.name)
                changed = True
            server.close()
            server.state, server.error = "disabled", ""     # an old failure is not why it is off
            print(f"  {S.OK}✓ {server.name} off{S.R} {S.GRAY}(/mcp enable {server.name} "
                  f"turns it back on){S.R}")
    if changed:
        ok, where = config.set_setting("MCP_DISABLED", listed)
        if not ok or not where.endswith(".json"):
            print(f"  {S.WARN}⚠ {where}{S.R}")
    _refresh_system_prompt(chat.messages)
    print()


def _listing(show, title: str, entries: list) -> None:
    """Print `show()` - or, when that is taller than the terminal, a list to move through.

    A long `/skills`, `/mcp` or `/plugin` scrolled its top off the screen. At a
    terminal it is a list instead: ↑↓ and PgUp/PgDn move, Enter prints that
    one in full, Esc closes. `entries` are (label, description, print it in
    full). Anywhere a list cannot be shown it is printed as before.
    """
    from aetheris import picker, tools
    captured = io.StringIO()
    with contextlib.redirect_stdout(captured):
        show()
    text = captured.getvalue()
    if len(entries) < 2 or text.count("\n") < tui.th() - 2 or not tools._can_pick():
        sys.stdout.write(text)
        return
    try:
        with config.speaking(), tui.hearing_ctrl_c():
            picked = picker.browse(f"{title}: {len(entries)}",
                                   [label for label, _, _ in entries],
                                   [about for _, about, _ in entries])
    except (RuntimeError, KeyboardInterrupt):
        sys.stdout.write(text)
        return
    if picked is None:
        print(f"  {S.MUTED}{title}: {len(entries)} - closed{S.R}\n")
        return
    print()
    entries[picked][2]()
    print()


def _mcp_listing(detail: str, only: str = "") -> None:
    """`/mcp tools|prompts|all [name]`: printed, or - taller than the terminal
    - a list of the tools and prompts, one shown in full on Enter."""
    server = mcp_client.get_server(only) if only else None
    servers = [server] if server else [] if only else mcp_client.all_servers()
    entries = []
    for server in servers:
        if server.state != "connected":
            continue
        if detail in ("tools", "all"):
            entries += [(mcp_client.qualified_name(server, tool.get("name", "")),
                         " ".join(str(tool.get("description") or "").split())[:100],
                         (lambda server=server, tool=tool: _print_mcp_item(server, tool)))
                        for tool in server.tools]
        if detail in ("prompts", "all"):
            entries += [(f"prompt {prompt.get('name', '')}",
                         " ".join(str(prompt.get("description") or "").split())[:100],
                         (lambda server=server, prompt=prompt: _print_mcp_item(server, prompt, True)))
                        for prompt in server.prompts]
    title = f"{only} - MCP" if only else "MCP"
    _listing(lambda: _show_mcp(detail, only), f"{title} {detail}", entries)


def _print_mcp_item(server, item: dict, prompt: bool = False) -> None:
    """One MCP tool or prompt in full: what it says it does, and what it takes."""
    import textwrap
    width = max(30, tui.tw() - 8)
    name = item.get("name", "")
    print(f"  {S.ACCENT}{'prompt ' + name if prompt else mcp_client.qualified_name(server, name)}"
          f"{S.R}  {S.MUTED}[{server.name}]{S.R}")
    for paragraph in str(item.get("description") or "").splitlines() or [""]:
        for line in textwrap.wrap(paragraph, width) or [""]:
            print(f"    {S.GRAY}{line}{S.R}")
    if prompt:
        arguments = [(a.get("name", ""), a.get("required"), "", a.get("description", ""))
                     for a in item.get("arguments") or [] if isinstance(a, dict)]
    else:
        schema = item.get("inputSchema") or {}
        required = set(schema.get("required") or [])
        arguments = [(key, key in required, (spec or {}).get("type", ""),
                      (spec or {}).get("description", ""))
                     for key, spec in (schema.get("properties") or {}).items()]
    if arguments:
        print(f"    {S.BOLD}takes{S.R}")
    for key, needed, kind, about in arguments:
        about = " ".join(str(about or "").split())
        print(f"    {S.WHITE}{key}{S.R}{S.WARN}{' *' if needed else ''}{S.R}"
              f"{f'  {S.MUTED}{kind}{S.R}' if kind else ''}"
              f"{f'  {S.GRAY}{about[:width]}{S.R}' if about else ''}")


def _connect_mcp_servers() -> list:
    """Bring up the configured MCP servers. Returns the ones that failed.

    This runs before the first system prompt is built, because the servers'
    tool lists are part of it.
    """
    if not config.MCP_ENABLED:
        return []
    pending = [s for s in mcp_client.load_servers().values() if s.state != "disabled"]
    if not pending:
        return []

    plural = "s" if len(pending) != 1 else ""
    sys.stdout.write(f"  {S.GRAY}⟳ connecting {len(pending)} MCP server{plural}… Ctrl+C skips{S.R}")
    sys.stdout.flush()
    try:
        mcp_client.connect_all()
    finally:
        sys.stdout.write("\r\033[K")
        sys.stdout.flush()
    return [s for s in pending if s.state == "failed"]


def _finish_mcp_startup(messages: list) -> None:
    """Wait for the servers start-up left connecting, then take their tools in.

    Start-up does not wait (`connect_all_in_background`): the first prompt
    used to appear only once the slowest server was up. What needs their
    tools - a turn, `/mcp` - calls this first; by then they are usually done.
    """
    if not mcp_client.startup_pending():
        return
    waiting = mcp_client.startup_running()
    # Straight to the terminal: a passing line, not part of what `/mcp` printed
    # (which is kept, and was keeping the escape that erases this).
    out = sys.__stdout__ or sys.stdout
    if waiting:
        out.write(f"  {S.GRAY}⟳ waiting for the MCP servers… Ctrl+C skips{S.R}")
        out.flush()
    try:
        servers = mcp_client.finish_startup()
    finally:
        if waiting:
            out.write("\r\033[K")
            out.flush()
    _refresh_system_prompt(messages)
    # The config files' own errors were said at start-up, when they were read.
    _report_mcp_problems([s for s in servers if s.state == "failed"], config_errors=False)


def _wrapped(text: str, indent: int = 6) -> list:
    """A message broken to the terminal's width, so none of it is lost."""
    import textwrap
    width = max(30, config.tw() - indent)
    lines = []
    for paragraph in str(text or "").splitlines() or [""]:
        lines.extend(textwrap.wrap(paragraph.strip(), width) or [""])
    return lines


def _report_mcp_problems(failed: list, config_errors: bool = True) -> None:
    for problem in getattr(mcp_client.load_servers, "errors", []) if config_errors else []:
        print(f"  {S.ERR}✗ {problem}{S.R}")
    for server in failed:
        # A few words each: a remote server's error page is pages long, and
        # `/mcp <name>` (named below) shows the whole reason.
        print(f"  {S.WARN}⚠ {server.name} mcp:{S.R} {S.MUTED}{mcp_client.short_error(server.error)}{S.R}")
    if failed:
        print(f"  {S.MUTED}  {S.ACCENT}/mcp <name>{S.GRAY} for details · "
              f"{S.ACCENT}/mcp reload{S.GRAY} to retry{S.R}\n")


def _say_login(text: str) -> None:
    """`/mcp login`'s lines: the address alone on its row, so it copies whole."""
    for line in text.splitlines():
        if line.startswith("http"):
            print(f"\n  {S.ACCENT}{line}{S.R}\n")
        else:
            print(f"  {S.INFO}{line}{S.R}")


def _ask_mcp_keys(server, names: list) -> bool:
    """Ask for each ${user_config.NAME} the server's entry uses, and store them.

    All or none: a blank answer stores nothing, so a half-typed login never
    replaces the keys that worked.
    """
    if remote.driven() and any(mcp_oauth.is_secret(name) for name in names):
        # `connect._ask` would refuse too, but with advice about /connect.
        print(f"  {S.WARN}⚠ An API key is only ever typed at the keyboard.{S.GRAY} "
              f"Run /mcp login {server.name} from the terminal.{S.R}\n")
        return False
    print(f"\n  {S.INFO}'{server.name}' asks for {len(names)} value(s).{S.R} "
          f"{S.MUTED}Kept in {mcp_oauth.TOKEN_PATH}, owner-only and never readable "
          f"by a tool.{S.R}\n")
    values = {}
    for name in names:
        value = connect._ask(f"  {S.INFO}{name}{S.R} {S.GRAY}(blank to cancel){S.R} {S.INFO}›{S.R} ",
                             title=f"{server.name}: {name}",
                             keyboard_only=mcp_oauth.is_secret(name))
        if not value:
            if not isinstance(value, connect.Cancelled):
                print(f"  {S.GRAY}Cancelled.{S.R}\n")
            return False
        values[name] = value
    mcp_oauth.set_user_config(server.name, server.config_file, values)
    return True


def _report_strays() -> None:
    """Point out state an older version wrote into this directory.

    Named, never touched. `sessions` and `memory.json` are ordinary enough
    names that moving one on sight would eventually take somebody's real work
    with it - so this says what it found and what to type, and stops there.
    """
    strays = paths.strays_in_cwd()
    if not strays:
        return
    print(f"  {S.MUTED}\u25c6 {', '.join(strays)} here look like state from an "
          f"older version.{S.R}")
    print(f"  {S.MUTED}  It now lives in {paths.home()}. Nothing has been moved; "
          f"to move it:{S.R}")
    print(f"  {S.GRAY}    mv {' '.join(strays)} {paths.home()}/{S.R}\n")


def _report_keyring() -> None:
    """Say so when the keyring hung at startup and keys fell back to the file.

    Otherwise all anybody sees is a start that took ten seconds longer, every
    time, and a key that may be missing.
    """
    why = keystore.trouble()
    if not why:
        return
    print(f"  {S.WARN}⚠ Keyring skipped: {why}.{S.R}")
    print(f"  {S.GRAY}  Keys stay in {providers.CONFIG_PATH} (owner-only) this run. "
          f"{S.ACCENT}/set KEYRING_ENABLED off{S.GRAY} (or "
          f"{S.ACCENT}{keystore.ENV_VAR}=off{S.MUTED}) stops asking it.{S.R}\n")


def _agent_label() -> str:
    """How this session appears to the other agents: its model, and its subject."""
    if config.SESSION_TITLE:
        return f"{config.MODEL} - {config.SESSION_TITLE}"
    return config.MODEL


def _report_agents(agent_id: str) -> None:
    """Say who else is already working here. Silent when nobody is.

    A solo session should not be told about a feature it has no use for, and a
    second terminal opened on the same project should not have to go looking to
    find out it is not alone.
    """
    if not agent_id:
        return
    others = channel.peers()
    if not others:
        return
    print(f"  {S.INFO}◆ You are agent {S.BOLD}{agent_id}{S.R}{S.INFO} here. "
          f"{len(others)} other agent(s) working in this project:{S.R}")
    for record in others:
        holds = ", ".join(record.get("holds") or [])
        print(f"  {S.GRAY}•{S.R} {S.WHITE}{record['id']}{S.R} "
              f"{S.MUTED}{record.get('label') or 'unknown model'}"
              f"{'  holding ' + holds if holds else ''}{S.R}")
    print(f"  {S.GRAY}  They can see you too. {S.ACCENT}/agents{S.GRAY} for the "
          f"board.{S.R}\n")


def _toolbar() -> str:
    """Under the prompt: the person's status line, if any, over the mode line.

    A note about the key just pressed has the mode line's row while it lasts:
    beside the mode, a narrow terminal would cut it off."""
    line = statusline.current()
    note = promptkeys.note()
    status = f"  {note}" if note else modes.status_line()
    if transcript.expanded and not note:
        status += f"  {S.GRAY}◆ expanded · Ctrl+O collapses{S.R}"
    return f"  {line}\n{status}" if line else status


def _status_info(chat) -> dict:
    """The session as the status line command is told about it."""
    provider = providers.current()
    return {"session_id": chat.session_id or "", "cwd": os.getcwd(),
            "model": provider.model, "model_label": provider.label or provider.name,
            "mode": modes.current(), "used_tokens": _estimate_tokens(chat.messages),
            "window": _get_ctx_budget()}


def _apply_vim_mode(session_pt) -> None:
    """Vi or emacs keys as `VIM_MODE` says now, so `/set` needs no restart."""
    from prompt_toolkit.enums import EditingMode
    session_pt.editing_mode = EditingMode.VI if config.VIM_MODE else EditingMode.EMACS


def _prompt_session(input=None, output=None):
    """The prompt the main loop reads from. `input`/`output` are for tests."""
    from aetheris.config import (SlashCommandCompleter, PathMentionCompleter,
                                  merge_completers, PromptSession, FileHistory)
    # Driven by the same table `/help` renders, so the menu and the help
    # cannot disagree about what exists - which is how several commands
    # ended up working, completable and undocumented - and so the menu can
    # say what each one does and what may follow it.
    completer = merge_completers([
        SlashCommandCompleter(complete_command),
        PathMentionCompleter(),
    ])
    session_pt = PromptSession(
        input=input,
        history=FileHistory(config.HISTORY_FILE),
        completer=completer,
        # Off the prompt's thread: a slow completer delays its menu, never the typing.
        complete_in_thread=True,
        # Pointed at the real stream rather than at whatever `sys.stdout`
        # happens to be: with a remote already open, `sys.stdout` is the
        # mirror, and everything this draws - the prompt itself included -
        # went out to the phone. See `remote.unmirrored_stdout`.
        # ... and beneath the recorder: `screen` keeps what the program
        # prints, and is told separately what a closed prompt left behind.
        output=output or config.create_output(
            stdout=screen.beneath(remote.unmirrored_stdout())),
        # A paste shown as its size, and a drag that selects by block.
        key_bindings=promptkeys.bindings(interrupt=_ctrl_c_at_prompt),
        # Vi keys when `/set VIM_MODE on`; `_apply_vim_mode` keeps it current.
        vi_mode=bool(config.VIM_MODE),
        mouse_support=config.Condition(lambda: config.MOUSE_SELECT),
        # The rule under the line being typed (`_open_prompt` has the one over
        # it), then the mode Shift+Tab moves through.
        # Erased when the prompt closes, so it never joins the scrollback;
        # `noreverse` because a toolbar is drawn in reverse video otherwise.
        bottom_toolbar=lambda: config.ANSI(f"{config._hr(width=config.tw())}\n{_toolbar()}"),
        style=config.Style.from_dict({"bottom-toolbar": "noreverse"}),
        # What colours the line itself once it starts with `!`. The banner
        # above comes from `_prompt_message`; between them, a command for
        # this machine never looks like a message for the model.
        lexer=config.ShellLineLexer(_shell_style()),
        # The menu has to open on its own for `@` to be discoverable: nobody
        # presses Tab after a character they have not been told completes.
        # See `config._wants_the_menu`.
        complete_while_typing=config.COMPLETE_WHILE_TYPING,
        # The menu opens above the box (below), so no rows are kept under it.
        reserve_space_for_menu=0,
    )
    try:
        _pin_to_bottom(session_pt)
    except Exception:
        pass          # a prompt_toolkit laid out otherwise: its own layout, then
    # Deleting the `/` has to take the menu - and the rows it scrolled the
    # screen up for - away again. prompt_toolkit keeps a completion state until
    # something cancels it.
    session_pt.default_buffer.on_text_changed += _close_menu_when_unwanted
    # So a drag knows which rows are above the prompt, wherever the
    # prompt has pushed them to.
    promptkeys.watch(session_pt.app)
    return session_pt


MENU_ROWS = 6                 # of the completion menu at once; the arrows reach the rest


def _pin_to_bottom(session_pt) -> None:
    """The prompt at the bottom of the terminal, its menu above it."""
    from prompt_toolkit.layout import ConditionalContainer, Dimension, FloatContainer, Window, walk
    from prompt_toolkit.layout.menus import CompletionsMenu
    root = session_pt.layout.container
    # The completion menu is a row of the layout, over the box: as the float it
    # is made as, it covers the rule and what is under the line.
    for box in list(walk(root)):
        if isinstance(box, FloatContainer):
            for menu in [each for each in box.floats if isinstance(each.content, CompletionsMenu)]:
                menu.content.content.dont_extend_height = config.Condition(lambda: True)
                menu.content.content.height = Dimension(min=1, max=MENU_ROWS)
                root.children.insert(0, menu.content)
                box.floats.remove(menu)
    # The prompt has every row left on the screen. They go over it, not between
    # the line and the rule under it, so that it is at the bottom of the
    # terminal - until the line is sent, which stays under what is above it.
    session_pt.layout.current_window.dont_extend_height = config.Condition(lambda: True)
    root.children.insert(0, ConditionalContainer(
        Window(), filter=config.Condition(lambda: not session_pt.app.is_done)))


def _close_menu_when_unwanted(buffer) -> None:
    """Shut the completion menu the moment the line stops asking for one.

    A `Condition` decides whether a menu is coming; a completion *state* is
    whether one is open, and stays so over a line that no longer starts with
    `/`, after the reason for it has been deleted.
    """
    global _menu_wanted, _band_rows
    try:
        wanted = bool(config.COMPLETE_WHILE_TYPING())
        if buffer.complete_state is not None and not wanted:
            buffer.cancel_completion()
        if (_menu_wanted and not wanted and _menu_freed is not None
                and not transcript.expanded):
            from prompt_toolkit.application import get_app
            if promptkeys.pushed(get_app()):
                # The menu scrolled the screen up and its rows stay, blank:
                # `_typed_or_remote` closes the prompt, and `_draw_again` puts
                # back the rows as they are now - before the prompt's own line
                # joins them.
                _band_rows = screen.snapshot()
                _menu_freed.set()
        _menu_wanted = wanted
    except Exception:
        pass          # a menu is a convenience; it never stops typing


# Whether the line asked for the completion menu at the last keystroke, and
# what is set when the menu, closing, left a band of blank rows behind.
_menu_wanted = False
_menu_freed: asyncio.Event | None = None
_band_rows: list | None = None          # the screen's rows when it was set


def _report_usage(messages: list[dict]) -> None:
    """Tell the remote what this conversation costs now.

    The phone has no `/usage` and no room for one, but it does have room for a
    number above the box - and "how much of the window is left" is the thing
    somebody driving from a train most wants and least can ask for.
    """
    try:
        remote.set_usage(_estimate_tokens(messages), _get_ctx_budget(),
                         len(token_turns()))
    except Exception:
        pass          # a number on a strip is never worth an exception


def _ring_if_long(seconds: float, out=None) -> bool:
    """Ring the terminal bell after a turn long enough to have been left alone.

    Somebody who waited thirty seconds has usually switched to another window,
    and the answer then sits there until they happen to look. A bell is the one
    signal every terminal has: most flash the tab or the taskbar with it. Not
    for a pipe - a bell in a log file is a stray byte nobody asked for.
    """
    threshold = config.TURN_BELL_SECONDS
    out = out or sys.stdout
    if not threshold or seconds < threshold:
        return False
    hooks.notify(f"The turn took {seconds:.0f}s and has finished")
    try:
        if not out.isatty():
            return False
        out.write("\a")
        out.flush()
    except (OSError, ValueError, AttributeError):
        return False
    return True


# Commands the link does not get to run. One entry, and the reasoning is the
# whole of it: everything else the remote can type it can also undo from there,
# and this is the one that takes away the thing it would need to.
_NOT_FROM_THE_REMOTE = ("/exit", "/quit", "/restart")


def _refused_from_remote(cmd: str) -> bool:
    """Is this a command the phone may not run? Says why, on both screens."""
    if cmd not in _NOT_FROM_THE_REMOTE or not remote.driven():
        return False
    print(f"  {S.WARN}◆ {cmd} is not taken from the remote.{S.MUTED} Closing the "
          f"session from a phone leaves the phone with nothing to reconnect to - "
          f"and this terminal with a prompt nobody asked to leave.{S.R}")
    print(f"  {S.GRAY}Type it at the keyboard, or {S.ACCENT}/remote off{S.GRAY} "
          f"to hand the session back to it.{S.R}\n")
    return True


def _print_above(text: str) -> None:
    """Print a line that arrives while a prompt is open.

    One `print`, and one place saying why it is one `print`: what makes this
    work is `patch_stdout(raw=True)` in `_read_line`, without which everything
    routed through here loses its escapes to prompt_toolkit's sanitising and
    arrives as `?[38;2;250;189;47m…`. Everything that prints above a live
    prompt - another agent's message, the remote's notices, the echo of a line
    typed there - comes through here, so that reason is written down once.
    """
    print(text)


def _show_remote_notices() -> None:
    """Who has been at the remote's door, printed as soon as the prompt is free.

    Written by the server's own threads and read here, exactly as the channel's
    messages are: a line printed from a request handler would land in the
    middle of a streaming answer.

    `◆` rather than anything more evocative: this is read on whatever terminal
    the person has, and Windows Terminal's default font has no glyph for U+26BF
    - the "squared key" that was here first came out as a replacement box.
    Geometric Shapes is the block everything else in this interface draws from
    for that reason. "Somebody opened the link" and "somebody
    tried a wrong token" are both things a person only finds useful while they
    can still act on them, which is at a prompt.
    """
    try:
        for text in remote.take_notices():
            _print_above(f"  {S.WARN}◆ {text}{S.R}")
    except Exception:
        pass          # the door is a convenience; it never stops the prompt


def _show_arrivals() -> list:
    """Print what other agents have said, as soon as the terminal is free.

    The model gets the same messages at the start of its next turn - the two
    have separate cursors on purpose, because a message the person has read on
    screen has not yet been read by the model, and the other way round.

    Returns what it printed, because the caller has one more decision to make
    about it: whether any of it should start a turn on its own.
    """
    arrived = []
    try:
        arrived = channel.take_for_screen()
        for entry in arrived:
            _print_above(f"  {S.PURPLE}✉ {channel.describe(entry)}{S.R}")
    except Exception:
        pass          # the board is a convenience; it never stops the prompt
    return arrived


# Turns the channel has started by itself since a person last typed anything.
# The budget is what stops two idle agents answering each other until morning;
# see `_auto_turn_armed`.
_auto_turns = 0
_auto_woke = False          # the line about to be returned is the channel's, not a person's
_auto_spent_said = False    # the budget has run out, and that was said once
# Direct questions that have been printed but not yet acted on. They are kept
# rather than answered on the spot because the two are not the same moment: the
# arrivals are drained just *before* the prompt opens, when there is no running
# application to exit, and again from the watcher once there is. Without this,
# a question that landed in the gap between a turn ending and the prompt opening
# would be printed and then waited on forever.
_auto_asked_by: list = []


def _auto_cap() -> int:
    """How many fruitless auto-turns are allowed. 0 is no ceiling."""
    return max(0, int(config.CHANNEL_AUTO_TURN_MAX or 0))


def _auto_turn_armed() -> bool:
    """Whether an arriving question may press Enter on this idle terminal."""
    if not config.CHANNEL_ENABLED or not config.CHANNEL_AUTO_TURN:
        return False
    cap = _auto_cap()
    return cap == 0 or _auto_turns < cap


def _auto_request(who: str) -> str:
    """The line the channel types, when it types one.

    Deliberately not the message itself: the message is already going in ahead
    of this, through `turn_note` and the model's own cursor, and putting it in
    twice would be two versions of one thing to keep in step. What this adds is
    the part a typed line carries and a delivered message does not - that it is
    being asked for *now*, and how far it is allowed to go.
    """
    return (f"[Channel] {who} messaged you directly and there is nobody at this "
            f"keyboard, so the channel pressed Enter for them. Their message is "
            f"just above. Answer it with send_agent_message (kind='answer'), "
            f"and if they asked "
            f"you to do something, DO IT yourself now rather than asking them to "
            f"- releasing a file you hold, or saying plainly what stops you. Do "
            f"not ask them a question back and do not report anything as done "
            f"that you have not done. Then stop: this is somebody else's "
            f"question, not a new job, and nobody is here to approve one.")


def _maybe_auto_turn(session_pt, arrived: list) -> bool:
    """Press Enter for a question that arrived at a terminal nobody is sitting at.

    This is the other half of the channel actually working. A message delivered
    into the context of a session that is idle at its prompt is delivered to
    nothing: the model does not read it until the *next* turn, and the next turn
    happens when a person comes back and types. So the agent that asked "are you
    finished with shared.py?" waits for somebody's lunch to end.

    Three things keep it from being a nuisance:

    - **only a direct message.** A broadcast is news, and in a project with six
      agents every one of them would wake and answer the same one;
    - **only an empty prompt.** A half-typed line is that person's, and exiting
      the prompt would throw it away without them ever seeing why;
    - **only `CHANNEL_AUTO_TURN_MAX` times** between one human line and the
      next. Two idle agents are a loop, and a loop that runs on a hosted model
      runs on somebody's money.

    Without `prompt_toolkit` there is no way in: `input()` cannot be interrupted,
    so the message waits for the next Enter exactly as it did before.
    """
    global _auto_turns, _auto_woke, _auto_spent_said
    for entry in arrived:
        # `wakes` is the second half of "only a direct message": an `answer` or
        # a `done` is information, and starting a turn on a terminal nobody is
        # sitting at to read information is how an unattended session ends up
        # holding a conversation instead of doing a job.
        if (channel.is_direct(entry) and channel.wakes(entry)
                and entry.get("from") not in _auto_asked_by):
            _auto_asked_by.append(entry["from"])
    if not _auto_asked_by or session_pt is None:
        return False
    if not _auto_turn_armed():
        # Said once, not every time: an agent being talked at is exactly the
        # situation where the reminder would repeat until it was noise.
        if config.CHANNEL_AUTO_TURN and not _auto_spent_said:
            _auto_spent_said = True
            print(f"  {S.GRAY}↪ {_auto_cap()} turns answered without you and "
                  f"nothing done in any of them; this one waits. Press Enter to "
                  f"take it.{S.R}")
        # Dropped rather than held: the person has it on screen now, and the
        # model gets it from its own cursor on whatever turn comes next. Holding
        # it would only mean a queue that grows for as long as nobody is here.
        _auto_asked_by.clear()
        return False

    prompt_app = getattr(session_pt, "app", None)
    if prompt_app is None or not getattr(prompt_app, "is_running", False):
        return False
    try:
        if prompt_app.current_buffer.text.strip():
            return False        # somebody is typing; the line is theirs
    except Exception:
        return False

    who = ", ".join(sorted(_auto_asked_by))
    _auto_turns += 1
    _auto_woke = True
    cap = _auto_cap()
    print(f"  {S.INFO}◆ {who} asked something and nobody is here; answering it "
          f"{S.MUTED}({_auto_turns}/{cap if cap else '∞'}){S.R}")
    try:
        prompt_app.exit(result=_auto_request(who))
    except Exception:
        _auto_turns -= 1
        _auto_woke = False
        return False
    _auto_asked_by.clear()
    return True


async def _watch_channel(session_pt=None) -> None:
    """While a prompt is waiting for a line, watch for another agent's message.

    Without this a reply only appears after the person presses Enter, which for
    the agent that asked the question means the answer arrives at some point
    after it stopped being useful. It runs only for as long as the prompt is
    open, so nothing here can print over a streaming answer.
    """
    while True:
        await asyncio.sleep(max(0.5, float(config.CHANNEL_POLL_SECONDS)))
        try:
            channel.heartbeat(_agent_label())
            arrived = _show_arrivals()
            _show_remote_notices()
        except Exception:
            return
        try:
            if _maybe_auto_turn(session_pt, arrived):
                return          # the prompt is closing; this line is answered
        except Exception:
            return              # never let the watcher be the reason a prompt dies


class _JobNote(str):
    """The line that passes a background job's ending on: nobody typed it, so an
    `@name` in the job's output names no file to attach."""


def _due_line() -> str:
    """The line a task would type into the prompt now, or "".

    What the person sent while the last turn ran comes first - they pressed
    Enter on it, and the turn ended before it could be read. Then a
    background command that has ended - something the model started is
    waiting on its answer - then a `/loop` or `/schedule` prompt that has
    fallen due. Each is handed out once: taking it moves it on.
    """
    queued = tui.take_steered()
    if queued:
        shown = " ".join(" ".join(queued).split())
        shown = shown if len(shown) <= 80 else shown[:79] + "…"
        _print_above(f"  {S.INFO}◆ sending what you typed:{S.R} {S.WHITE}{shown}{S.R}")
        return "\n".join(queued)
    if config.BACKGROUND_WAKE:
        ended = background.take_finished()
        if ended:
            ids = ", ".join(job.id for job in ended)
            _print_above(f"  {S.INFO}◆ background job {ids} ended; passing it to "
                         f"the model{S.R}")
            # Made safe here: the main loop would hand back a plain `str` for it.
            return _JobNote(config.safe_text(background.note(ended)))
    task = scheduler.due()
    if task is None:
        return ""
    kind = (f"/loop every {scheduler.every_text(task.every)}" if task.repeats
            else "/schedule")
    first = task.prompt.splitlines()[0] if task.prompt else ""
    shown = first if len(first) <= 80 else first[:79] + "…"
    _print_above(f"  {S.INFO}◆ {task.id} {S.MUTED}({kind}):{S.R} {S.WHITE}{shown}{S.R}")
    return task.prompt


def _maybe_task_turn(session_pt) -> bool:
    """Type a due task's line into an empty, open prompt. True when it did.

    The same door the channel uses for a question nobody is here to answer
    (`_maybe_auto_turn`), and the same rule: never over a half-typed line.
    The line is the person's own work - a prompt they asked to have sent - so
    it does not spend the channel's budget, but it is not a person arriving
    either (`_auto_woke`).
    """
    global _auto_woke
    prompt_app = getattr(session_pt, "app", None)
    if prompt_app is None or not getattr(prompt_app, "is_running", False):
        return False
    try:
        if prompt_app.current_buffer.text.strip():
            return False        # somebody is typing; the task waits for them
    except Exception:
        return False
    line = _due_line()
    if not line:
        return False
    _auto_woke = True
    try:
        prompt_app.exit(result=line)
    except Exception:
        _auto_woke = False
        return False
    return True


async def _watch_tasks(session_pt) -> None:
    """While the prompt is open, type whatever task falls due into it."""
    while True:
        await asyncio.sleep(1.0)
        try:
            if _maybe_task_turn(session_pt):
                return
        except Exception:
            return              # never let the watcher be the reason a prompt dies


# One box takes two completely different things: a message for the model, and -
# behind a `!` - a command for this machine. They used to look identical while
# being typed, and the first sign that a line was a shell command was the shell
# command running. So the box says which it is, before Enter rather than after.
def _shell_style() -> str:
    return config.fg_style(S.WARN)


def _prompt_message(shell=None) -> str:
    """The prompt, which says `Shell` over itself while a `!` is being typed.

    `shell` says so for a line that is no longer being typed - the one the
    prompt left on screen when it closed.
    """
    if shell is None:
        shell = bool(getattr(config, "typing_shell", None)) and config.typing_shell()
    if shell:
        # What becomes of the output is the one thing not visible from the
        # line itself, and `RETURN_SHELL_OUTPUT` decides it either way.
        fate = ("the model sees it and its output with your next message"
                if config.RETURN_SHELL_OUTPUT else "not shown to the model")
        return (f"{S.WARN}{S.BOLD}Shell{S.R}{S.MUTED} - runs on this machine as "
                f"you; {fate}{S.R}\n"
                f"{S.WARN}{S.BOLD}❯{S.R} ")
    return f"{S.USER_CLR}{S.BOLD}❯{S.R} "


def _open_prompt() -> str:
    """The prompt while it is typed at: under a rule, which goes once the line
    is sent - what stays on screen is `_prompt_message` alone."""
    from prompt_toolkit.application import get_app
    rule = "" if get_app().is_done else f"{config._hr(width=config.tw())}\n"
    return rule + _prompt_message()


async def _remote_line() -> str:
    """A line typed on the remote, as soon as there is one."""
    while True:
        await asyncio.sleep(0.25)
        line = remote.take_line()
        if line:
            return line


def _echo_remote(line: str) -> str:
    """Print a remotely typed line where a typed one would have been.

    The person at this keyboard has to be able to read the transcript
    downwards and see what was asked, even when it was asked from a train.
    """
    _print_above(f"{S.USER_CLR}{S.BOLD}❯{S.R} {line}  {S.MUTED}(from the remote){S.R}")
    remote.set_driver("remote")
    return line


# What `_read_line` returns when the prompt closed for a call from Attacca rather
# than for a line: the main loop serves it - outside `patch_stdout`, where an
# approval prompt reads the keyboard the ordinary way - and opens the prompt
# again without starting a turn.
IDLE_CALL = object()
_kept_typing = ""             # half a line, set aside while a call was served

# What `_read_line` returns when a turn started somewhere else - a message typed
# into Attacca's web app, on the session this terminal is in - has something to
# show. The main loop draws it the way it draws a turn started here.
WEB_TURN = object()

# What `_read_line` returns when the terminal changed size under an open prompt:
# the main loop draws the conversation again at the new size and opens the
# prompt again, with whatever was half-typed put back.
RESIZED = object()

# What `_read_line` returns for Ctrl+O: the main loop prints the last turn in
# full and opens the prompt again, with what was half-typed put back.
EXPANDED = object()
RESIZE_POLL = 0.15            # seconds between looks at the terminal's size
_drawn_size = None            # (columns, rows) the screen was last laid out for


def _terminal_size() -> tuple:
    return config.tw(), config.th()


def _size_changed() -> bool:
    """Whether the terminal is no longer the size the screen was drawn at.

    The first look only records it: until something has been drawn there is
    nothing a size could be wrong for.
    """
    global _drawn_size
    now = _terminal_size()
    if _drawn_size is None:
        _drawn_size = now
    return now != _drawn_size


async def _resized() -> bool:
    """Resolves once the terminal has settled at a size it was not drawn at.

    Polled rather than told: there is no SIGWINCH on Windows, and while a
    prompt is open prompt_toolkit holds that handler anyway. Settled, because
    dragging a window edge passes through dozens of sizes a second and every
    redraw is the whole conversation - only the size it stops at is worth one.
    """
    _size_changed()
    last = _terminal_size()
    while True:
        await asyncio.sleep(RESIZE_POLL)
        now = _terminal_size()
        if now == last and _size_changed():
            return True
        last = now


# Commands whose output is kept with the conversation (`transcript.aside`), so
# that a resized window or a resumed session shows it again. Ones that only
# report: never `/remote` or `/connect`, which can print a key or a token.
# Not `/set`: it can restart the remote, which puts a tee of its own on
# sys.stdout, and lists every setting's value.
_KEPT_COMMANDS = {"/help", "/skills", "/mcp", "/plugin", "/plugins", "/commands", "/hooks",
                  "/perms", "/agents", "/context", "/usage", "/doctor", "/models", "/diff",
                  "/tasks"}
_NOT_KEPT_SUB = {"login", "logout", "prompt", "connect", "reconnect", "reload"}
# A value after a secret-looking flag or query key, or a URL's password: an MCP
# server's command line can carry its key (`--api-key ...`), and what is kept
# goes into the session file. The flag starts a word (not `re-authenticate`),
# its value is on the same line, and an escape ends it so the colour stays.
# What kept output is checked for before it is saved: a value given to a flag,
# a query parameter, an environment assignment or a header whose *name* ends in
# a word that says it is secret. Only the last word counts, so `--api-key`,
# `GITHUB_TOKEN` and `accessToken` are secret and `--max-tokens`,
# `--tokenizer`, `--keyboard` and `--secret-name` are not. The test is in the
# pattern itself: a name that is not secret never matches, so it cannot swallow
# a secret that follows it on the line.
_SECRET_NAME = (r"(?:[A-Za-z0-9]+[-_])*(?:[A-Za-z0-9]*[a-z0-9](?=[A-Z]))?"
                r"(?i:authorization|credentials|credential|password|passwd|apikey|"
                r"bearer|secret|token|auth|pass|pwd|key|pat)(?![\w-])")
_VALUE = r"(?:\"[^\"\n]*\"?|'[^'\n]*'?|[^\s\x1b&'\"]+)"
_SECRET_VALUE = re.compile(
    r"((?<![\w-])--?" + _SECRET_NAME + r"(?:=|[ \t]+))" + _VALUE
    + r"|([?&]" + _SECRET_NAME + r"=)[^\s&#\x1b'\"]+"
    + r"|((?<![\w-])" + _SECRET_NAME + r":[ \t]*)[^\n\"'\x1b]+"
    + r"|((?<![\w-])" + _SECRET_NAME + r"=)" + _VALUE
    + r"|(\bmysql\w*\b[^\n]*?[ \t]-p)[^\s\x1b]+"
    + r"|(://[^/\s:@\x1b]+:)[^@\s\x1b]+(?=@)")


def _masked(text: str) -> str:
    text = vault.redact(text)
    return _SECRET_VALUE.sub(lambda m: next(g for g in m.groups() if g is not None) + "****", text)


class _Tee:
    """sys.stdout as it was, with what passes through it kept as well.

    `target`, as the screen recorder and the remote's mirror name the stream
    they wrap, so either can see through this one.
    """

    def __init__(self, target, kept: list):
        self.target, self._kept = target, kept

    def write(self, text):
        if self._kept is not None:          # None once it has been taken off
            self._kept.append(text)
        return self.target.write(text)

    def __getattr__(self, name):
        return getattr(self.target, name)


@contextlib.contextmanager
def _kept_output(cmd: str):
    """What a `_KEPT_COMMANDS` command prints, as a list of the pieces written."""
    words = cmd.split()
    if not words or words[0] not in _KEPT_COMMANDS or (len(words) > 1 and words[1] in _NOT_KEPT_SUB):
        yield []
        return
    kept: list = []
    tee = sys.stdout = _Tee(sys.stdout, kept)
    try:
        yield kept
    finally:
        if sys.stdout is tee:
            sys.stdout = tee.target
        else:
            # Something wrapped it meanwhile: take it out of the chain wherever
            # it is, so it does not go on keeping everything printed after.
            kept.clear()
            layer = sys.stdout
            while layer is not None and getattr(layer, "__dict__", {}).get("target") is not tee:
                layer = getattr(layer, "__dict__", {}).get("target")
            if layer is not None:
                layer.target = tee.target
            tee._kept = None        # if it could not be found, at least it keeps nothing


# Reports that open in the viewer (`picker.page`) when taller than the
# terminal. Not the three whose long listing is already a list to browse.
_PAGED_COMMANDS = (_KEPT_COMMANDS | {"/system", "/changelog"}) - {"/skills", "/mcp", "/plugin", "/plugins"}


@contextlib.contextmanager
def _paged_output(cmd: str):
    """Hold what a report command prints; taller than the terminal, show it in the viewer.

    Printed, a long `/help all` or `/diff` scrolled its top off the screen.
    Shown in the viewer, the screen is left as it was plus one line saying
    so. One that fits, or with no terminal to draw on, is printed as before.
    """
    from aetheris import picker, tools
    words = cmd.split()
    if (not words or words[0] not in _PAGED_COMMANDS
            or (len(words) > 1 and words[1] in _NOT_KEPT_SUB) or not tools._can_pick()):
        yield
        return
    held = io.StringIO()
    try:
        with contextlib.redirect_stdout(held):
            yield
    except BaseException:
        sys.stdout.write(held.getvalue())       # what it printed before failing
        raise
    text = held.getvalue()
    rows = len(picker.Pager(text).rows(tui.tw())) if text.strip() else 0
    if rows < tui.th() - 2:
        sys.stdout.write(text)
        return
    try:
        with config.speaking(), tui.hearing_ctrl_c():
            picker.page(words[0], text)
    except (RuntimeError, KeyboardInterrupt):
        sys.stdout.write(text)
        return
    if remote.running():
        remote.publish(text)                    # the phone has no viewer; it gets the text
    print(f"  {S.MUTED}{words[0]}: {rows} lines - closed{S.R}\n")


def _draw_again(messages: list[dict]) -> None:
    """After the prompt closed for `RESIZED`: the screen, as it should be now.

    A terminal of a new size is drawn again for it (`_redraw`). One that only
    has a completion menu's blank rows under the prompt gets back the rows it
    showed, exactly - what `/mode` or an error printed included, which a
    redraw from the conversation would lose.
    """
    global _band_rows
    rows, _band_rows = _band_rows, None
    if rows is None or _size_changed():
        _redraw(messages)
        return
    mirrored, sys.stdout = sys.stdout, remote.unmirrored_stdout()
    try:
        screen.restore(rows, screen.beneath(sys.stdout))
    finally:
        sys.stdout = mirrored


def _redraw(messages: list[dict]) -> None:
    """The screen again from the top, laid out for the size it is now.

    A terminal does not reflow what was printed for another width: narrower,
    every rule, table and code frame wraps into a second ragged line; wider,
    the whole transcript stays in the left part of the window. The conversation
    is the part that can be drawn again, so it is, the way a resumed one is.
    What a listing printed - `/help`, `/skills` - is put back between the
    messages it came after (`transcript.aside`).

    Not mirrored: the remote has its own width and already has every line.
    """
    global _drawn_size
    _drawn_size = _terminal_size()
    mirrored, sys.stdout = sys.stdout, remote.unmirrored_stdout()
    try:
        _clear_screen()
        _welcome()
        _replay_session(messages)
        sys.stdout.flush()
    finally:
        sys.stdout = mirrored


# The screen as it was when Ctrl+O expanded it - the ledger's rows - so that
# collapsing puts back exactly that, rather than a re-rendering of it.
_before_expanding: list | None = None


def _toggle_transcript() -> None:
    """Ctrl+O: the cut blocks opened, and pressed again, as it was.

    Expanding swaps the rows of each cut thought, call or result for the whole
    of it (`transcript.expand`) and leaves every other row on screen as it was;
    only when no row says what it shows is every turn drawn again in full.
    Collapsing does not
    draw anything again: it puts back the rows that were on screen before, so
    the token lines, the commits, the verify results and the spacing are what
    they were, and nothing appears that was not there. Re-rendering the
    collapsed view from the record of each turn came out close to the live
    screen but never the same, which is worse than plainly different.
    """
    global _before_expanding
    if not transcript.turns() and transcript.expand(screen.snapshot()) is None:
        transcript.show()
        return
    mirrored, sys.stdout = sys.stdout, remote.unmirrored_stdout()
    try:
        if transcript.toggle():
            _before_expanding = screen.snapshot()
            opened = transcript.expand(_before_expanding)
            if opened is None:
                # Nothing on screen says where a cut block is - a session from
                # an older version, or rows long scrolled out: drawn again whole.
                _clear_screen()
                transcript.show(full=True)
            else:
                screen.restore(opened, screen.beneath(sys.stdout))
        else:
            _collapse_transcript()
        sys.stdout.flush()
    finally:
        sys.stdout = mirrored


def _collapse_transcript(keep_last: bool = False) -> None:
    """The screen from before Ctrl+O expanded it.

    `keep_last` carries the row just under it over too: the line a person
    typed and sent while it was expanded, which belongs to the turn about to
    start and not to the expanded view it was typed under.
    """
    global _before_expanding
    transcript.expanded = False
    rows, _before_expanding = _before_expanding, None
    if rows is None:
        # Nothing to put back - drawn the way a redraw draws it instead.
        _clear_screen()
        _welcome()
        transcript.show(full=False)
        return
    if keep_last:
        last = screen.snapshot()[-1:]
        rows = rows + last
    screen.restore(rows, screen.beneath(sys.stdout))


def _leave_expanded(user_input) -> None:
    """Something other than Ctrl+O came back from the prompt while expanded."""
    global _before_expanding
    if not transcript.expanded:
        return
    if user_input is RESIZED:
        # The rows were laid out for the old width; the redraw replaces both.
        transcript.expanded, _before_expanding = False, None
        return
    mirrored, sys.stdout = sys.stdout, remote.unmirrored_stdout()
    try:
        _collapse_transcript(keep_last=isinstance(user_input, str))
        sys.stdout.flush()
    finally:
        sys.stdout = mirrored


async def _set_aside(session_pt, typed) -> None:
    """Close the prompt for something other than Enter, keeping the line.

    Taken off the screen as well: it comes back in the next prompt, and left
    here it read as a line that had been sent - and stood there twice once it was.
    """
    global _kept_typing
    _kept_typing = session_pt.default_buffer.text
    session_pt.app.erase_when_done = True
    typed.cancel()
    try:
        await typed
    except (asyncio.CancelledError, Exception):
        pass
    finally:
        session_pt.app.erase_when_done = False


# Ctrl+C stops what is running. Leaving takes a second one within this many
# seconds - one press used to end the program from anywhere, a turn half
# answered included, and the key that means "not that" is pressed too often
# for it to also mean "and close everything".
EXIT_WINDOW = 1.0
_last_interrupt = 0.0         # when Ctrl+C was last pressed, by `time.monotonic`
_leaving = False              # that press was the second inside the window
_stoppable = False            # something is listening for a Ctrl+C right now
tui.can_stop = lambda: _stoppable   # Esc during a reply stops it where Ctrl+C would
_deferred_interrupt = False   # one was pressed where nothing was; say so later


class _Signalled(KeyboardInterrupt):
    """A Ctrl+C that arrived as a signal, and has been counted already."""


def _count_interrupt() -> None:
    global _last_interrupt, _leaving
    now = time.monotonic()
    _leaving = now - _last_interrupt <= EXIT_WINDOW
    _last_interrupt = now


def _interrupted(caught=None) -> bool:
    """Whether the Ctrl+C just caught is the one that leaves.

    One press is counted once. A signal is counted by the handler that
    received it, and reaches here as `_Signalled` or as the cancellation the
    handler asked for; the key read by an open prompt is counted by
    `_ctrl_c_at_prompt` and arrives as `_Signalled` too. A plain
    `KeyboardInterrupt` - `input()` with no prompt_toolkit - nobody has
    counted yet.
    """
    global _leaving
    if shell_session.exiting:       # SIGTERM or a hang-up cancels the prompt as well
        return True
    if not isinstance(caught, (_Signalled, asyncio.CancelledError)):
        _count_interrupt()
    leaving, _leaving = _leaving, False
    return leaving


def _say_how_to_leave() -> None:
    """Say how to leave under the prompt, not on a line of the conversation.

    The row of the mode is where a drag already says what it copied, and this
    belongs in the same place: printed, the notice pushed the
    conversation up a line every time the key was pressed, for something that
    is over in a second. A terminal without prompt_toolkit has no such row, so
    there it is still a line of its own.
    """
    said = "Press Ctrl+C again to quit"
    if config.PROMPT_TOOLKIT_AVAILABLE:
        promptkeys.say(said, EXIT_WINDOW)
        return
    print(f"  {S.GRAY}{said}{S.R}\n")


def _say_stopped(leaving: bool) -> None:
    """After what was running was stopped: by Esc, what now; by Ctrl+C, how to leave."""
    if tui.escaped:
        tui.escaped = False
        print(f"\r\033[K  {S.GRAY}⎿ Interrupted · What should Aetheris do instead?{S.R}\n")
    elif not leaving:
        _say_how_to_leave()


def _ctrl_c_at_prompt(event) -> None:
    """Ctrl+C at the open prompt, answered without closing it.

    Closed, the prompt left its row behind and opened again under it: every
    press pushed the conversation up a line, for a notice that is gone in a
    second. Here the first press clears what was typed - kept in the history,
    so Up brings it back - and says how to leave under the same row; only the
    second, inside `EXIT_WINDOW`, closes the prompt. Raised as `_Signalled`
    because it has been counted already.
    """
    _count_interrupt()
    if _leaving:
        event.app.exit(exception=_Signalled(), style="class:aborting")
        return
    event.current_buffer.reset(append_to_history=True)
    _say_how_to_leave()


async def _absorb_cancel() -> None:
    """Take the cancellation a Ctrl+C left pending, so the next await is clean.

    The handler cancels the main task *and* raises into whatever holds the
    thread, because it cannot tell which of the two will be listened to. When
    the raise was the one caught, the cancellation is still owed - and would
    arrive at the next prompt as a second Ctrl+C nobody pressed.
    """
    try:
        await asyncio.sleep(0)
    except asyncio.CancelledError:
        pass
    task = asyncio.current_task()
    uncancel = getattr(task, "uncancel", None)        # Python 3.11
    while uncancel is not None and task.cancelling():
        uncancel()


async def _settle_caught(pressed_at: float) -> bool:
    """After code that catches its own Ctrl+C. Returns whether to leave.

    A `!command` or a call from Attacca stops on Ctrl+C and returns as if
    nothing happened - but the handler asked for the main task's cancellation
    too, and left owed, it closed the next prompt the moment it opened: a
    second press nobody made, and a dead prompt row left on screen. `pressed_at`
    is `_last_interrupt` from before the code ran.
    """
    if _last_interrupt == pressed_at:
        return False
    await _absorb_cancel()
    if _interrupted(_Signalled()):          # counted by the handler already
        return True
    _say_how_to_leave()
    return False


def _own_ctrl_c():
    """Take SIGINT for the life of the loop. Returns what puts it back.

    `asyncio.run` installs a handler of its own: the first Ctrl+C cancels the
    main task, and every one after it - an hour later, in another turn - is
    raised as `KeyboardInterrupt` wherever the thread happens to be, the event
    loop's own code included. That is a program that survives exactly one
    stopped turn. This one stops what is running each time, and ends the
    program only for a second press inside `EXIT_WINDOW`.

    While a prompt is open the terminal is raw and Ctrl+C is a key, not a
    signal, so none of this runs: `_ctrl_c_at_prompt` answers the key itself.
    """
    try:
        loop, task = asyncio.get_running_loop(), asyncio.current_task()
        before = signal.getsignal(signal.SIGINT)
    except (RuntimeError, ValueError):
        return lambda: None

    def pressed(signum, frame):
        global _deferred_interrupt, _leaving
        from aetheris import tui
        if tui.escaped:           # Esc (`typebox._stop_turn`): never one towards leaving
            _leaving = False
        else:
            _count_interrupt()
        # Whether the main coroutine is what the signal interrupted: a tool
        # running, a command being waited on. Otherwise the loop is idle and
        # the coroutine is parked at an `await`.
        holding = asyncio.current_task(loop) is task
        # A question on screen catches its own Ctrl+C, wherever it was asked
        # from - a slash command's "Select ›" as much as a turn's "Allow?" -
        # and so does a pairing code waiting to be approved.
        heard = _stoppable or (holding and tui.listening)
        if not heard and tui.escaped:
            tui.escaped = False   # the turn it was for has just ended
            return
        if not heard and not _leaving:
            # A slash command half-way through: nothing catches a Ctrl+C here,
            # and raised it would end the program on one press. Said when the
            # prompt opens; a second press is what the rest of this is for.
            _deferred_interrupt = True
            return
        if _stoppable or _leaving:
            task.cancel()
        if holding:
            raise _Signalled()
        loop.call_soon_threadsafe(lambda: None)       # out of a long select()

    try:
        signal.signal(signal.SIGINT, pressed)
    except (ValueError, OSError):                     # not the main thread
        return lambda: None

    def restore():
        try:
            signal.signal(signal.SIGINT, before)
        except (ValueError, OSError, TypeError):
            pass
    return restore


def _shut_down() -> None:
    """What leaving does, however it was asked for."""
    hooks.say(hooks.run_event("SessionEnd", {"reason": "exit"}))
    channel.leave()
    remote.stop()
    mcp_client.shutdown()
    if providers.current().drives_turns:
        from aetheris import attacca
        attacca.disconnect()


def _leave(session_id) -> None:
    """Shut down and say goodbye, with how to open this session again when it
    was saved."""
    _shut_down()
    print(f"\n  {S.GRAY}Goodbye!{S.R}")
    if session_id and config.SAVE_CHAT_HISTORY and isinstance(load_session(session_id), dict):
        quoted = (subprocess.list2cmdline([session_id]) if config.CURRENT_OS == "Windows"
                  else shlex.quote(session_id))
        print(f"  {S.GRAY}Resume this session with:{S.R}\n"
              f"  {S.ACCENT}aetheris --resume {quoted}{S.R}")
    print()


def _attacca_listening() -> bool:
    """Whether a call from Attacca can arrive while the prompt is open."""
    if not providers.current().drives_turns:
        return False
    from aetheris import attacca
    return attacca.connected()


def _attacca_plans() -> bool:
    """Whether Attacca's own plan mode takes the message, so no note has to ask.

    Its agent is made to plan by how the message is sent - as a plan-mode job -
    and telling it as well to call this machine's `submit_plan_for_approval`
    would be asking for two plans.
    """
    if not providers.current().drives_turns:
        return False
    from aetheris import attacca
    return attacca.plans_here()


async def _attacca_activity() -> bool:
    """Resolves once a turn started elsewhere has something to show here."""
    from aetheris import attacca
    return await attacca.activity()


async def _attacca_call() -> bool:
    """Resolves once a call from Attacca is waiting. Looks; never takes one.

    Taking it here would lose it whenever the keyboard won the same race - the
    call would be off the queue with nobody left to answer it. So this only
    sees that something is there, and `attacca.serve_waiting` takes it.
    """
    from aetheris import attacca
    while not attacca.call_waiting():
        await asyncio.sleep(attacca.IDLE_POLL)
    return True


def _serve_idle_calls() -> None:
    """Run what Attacca's agent asked for while the prompt was open."""
    from aetheris import attacca
    try:
        attacca.serve_waiting()
    except KeyboardInterrupt:
        print(f"\n  {S.GRAY}Stopped - the agent was told the call was cancelled.{S.R}")
    except Exception as error:
        connect._print_problem("Could not serve a call from Attacca", error)
    print()


async def _follow_web_turn(messages: list, session_id):
    """Draw a turn somebody started in Attacca's web app. Returns the session id.

    What it said is kept in the conversation and saved with it, so the session
    file reads as the session did - whichever screen each line was typed on.
    A Ctrl+C is the caller's: it looks away from the turn rather than stopping
    it, since it was never this terminal's turn to stop.
    """
    from aetheris import attacca
    remote.set_busy(True)
    try:
        grew = await attacca.follow(messages)
    except Exception as error:
        grew = False
        attacca.stop_watching_session()
        connect._print_problem("Could not follow the turn on Attacca", error)
    finally:
        remote.set_busy(False)
    if grew:
        config.repair_messages(messages)
        session_id = save_session(messages, session_id)
        session_id = await _name_from_attacca(session_id)
    return session_id


async def _name_from_attacca(session_id):
    """Take the session's title from Attacca, which wrote it. Returns the id.

    A title is a side question to a model, and with Attacca driving there is
    no model here to ask - but there is no need to: Attacca names every
    session from its first message, in the language it was written in. So the
    saved session is filed under the name the web app shows for it.
    """
    if not (config.AUTO_TITLE and not config.SESSION_TITLE and session_id):
        return session_id
    from aetheris import attacca
    title = clean_title(await attacca.title_when_named())
    if title:
        session_id = rename_session(session_id, title)
        print(f"  {S.MUTED}✎ session titled: {S.GRAY}{config.SESSION_TITLE}{S.R}\n")
    return session_id


async def _prompt(session_pt, message, kept: str):
    """The prompt, with Ctrl+C handed back as a value instead of raised.

    It runs as a task so it can be raced, and a task is the one place a
    `KeyboardInterrupt` cannot be raised from: asyncio re-raises it straight out
    of the event loop rather than into whoever awaits the task. The main loop's
    `except KeyboardInterrupt` never saw it, the program left through
    `asyncio.run` instead of saying goodbye, and the task was reported at exit
    as "Task exception was never retrieved". Returned, it is raised again by
    `_typed_or_remote`, which is an ordinary coroutine and can.
    """
    left = None
    _apply_vim_mode(session_pt)
    try:
        # `default` only when there is something to put back, so every prompt
        # that never met an Attacca call opens exactly the way it always did.
        left = await (session_pt.prompt_async(message, default=kept) if kept
                      else session_pt.prompt_async(message))
        return left
    except KeyboardInterrupt as interrupt:
        return interrupt
    finally:
        _account_for_prompt(session_pt, left)


def _account_for_prompt(session_pt, line) -> None:
    """Tell `screen` what the prompt left behind when it closed.

    The prompt draws straight on the terminal, so the ledger of what is on
    screen never saw it - and the line it leaves is a row like any other,
    between the answer above it and the one about to be printed.
    """
    if isinstance(line, promptkeys.Expand) or session_pt.app.erase_when_done:
        return        # Ctrl+O draws the screen again; the prompt row goes with it
    try:
        if line is None:
            line = session_pt.default_buffer.text
        shell = line.lstrip().startswith(_shell_prefix())
        screen.typed(_prompt_message(shell) + (S.WARN if shell else ""), line)
    except Exception:
        pass          # a selection off by a row is not worth a failed prompt


async def _typed_or_remote(session_pt, message) -> str:
    """Whichever comes first: a line typed here, or one typed on the remote.

    The prompt is cancelled when the remote wins, which costs whatever was
    half-typed at this keyboard. That is the right way round: a person who is
    at the keyboard is the one who can see the line disappear and type it
    again, and the alternative - holding the remote's line until somebody
    presses Enter here - is exactly the hang the remote exists to avoid.

    A terminal resized under the prompt closes it too, keeping the line, and
    `RESIZED` sends the main loop off to draw the screen again at the new size.
    """
    global _kept_typing, _menu_freed, _menu_wanted
    kept, _kept_typing = _kept_typing + tui.take_typed_ahead(), ""
    _menu_freed, _menu_wanted = asyncio.Event(), False
    typed = asyncio.ensure_future(_prompt(session_pt, message, kept))
    # Before there is a link too: it may come up while this prompt is open.
    listening = providers.current().drives_turns
    called = asyncio.ensure_future(_attacca_call()) if listening else None
    web = asyncio.ensure_future(_attacca_activity()) if listening else None
    waiting = asyncio.ensure_future(_remote_line()) if remote.running() else None
    resized = asyncio.ensure_future(_resized())
    # A menu that left blank rows behind is answered as a resize is: drawn again.
    freed = asyncio.ensure_future(_menu_freed.wait())
    contestants = {typed, resized, freed} | {c for c in (waiting, called, web) if c is not None}
    try:
        done, _ = await asyncio.wait(contestants, return_when=asyncio.FIRST_COMPLETED)
    except asyncio.CancelledError:
        # `wait` does not cancel what it was waiting on. Left alone the prompt
        # would go on holding the terminal under whatever is drawn next.
        for contestant in contestants - {typed}:
            contestant.cancel()
        await _set_aside(session_pt, typed)
        await asyncio.gather(*contestants, return_exceptions=True)
        raise
    if typed in done:
        for other in (waiting, called, web, resized, freed):
            if other is not None:
                other.cancel()
        if waiting is not None:
            remote.set_driver("terminal")
        line = typed.result()
        if isinstance(line, KeyboardInterrupt):
            raise line
        if isinstance(line, promptkeys.Expand):
            _kept_typing = str(line)
            return EXPANDED
        if isinstance(line, _JobNote):
            return line
        # What was pasted goes as it was; the box only showed its size.
        return promptkeys.expand_pastes(line).strip()

    if waiting is None or waiting not in done:
        if waiting is not None:
            waiting.cancel()
        heard = web is not None and web in done
        rung = called is not None and called in done
        for other in (called, web, resized, freed):
            if other is not None:
                other.cancel()
        if rung and not heard:
            # A call is usually the first sign of a turn started in the web
            # app, a moment ahead of the events that say whose it is.
            from aetheris import attacca
            heard = attacca.activity_now()
        if heard:
            # Somebody typed into this session from somewhere else. The box
            # closes so their turn can be drawn; the line is kept, as below.
            await _set_aside(session_pt, typed)
            return WEB_TURN
        if rung:
            # Attacca's agent wants a tool run, and nobody here asked it anything.
            # Whatever was half-typed is kept and put back when the prompt reopens -
            # it was not this person's mistake that the box closed under them.
            await _set_aside(session_pt, typed)
            return IDLE_CALL
        # Only the terminal changed size. Kept the same way: the box is closed
        # so the screen can be drawn again around it, not because of anything
        # typed in it.
        await _set_aside(session_pt, typed)
        return RESIZED

    for other in (called, web, resized, freed):
        if other is not None:
            other.cancel()
    typed.cancel()
    try:
        await typed
    except (asyncio.CancelledError, Exception):
        # The CancelledError is the one just asked for; anything else is
        # `prompt_toolkit` objecting to being stopped mid-line, which is not
        # worth losing the line that arrived over.
        pass
    return _echo_remote(waiting.result())


async def _read_line(session_pt) -> str:
    """One line from the person - or from the remote, or from the channel.

    Three things can put a line here and only one of them is somebody typing at
    this keyboard. `_watch_channel` exits the prompt when another agent asks a
    direct question and the box is empty; `_typed_or_remote` returns whatever a
    phone sent, whichever arrived first. `_auto_woke` says which of the three
    happened, and that is what refills the auto-turn budget - a person typing
    anything at all is the signal that somebody is here again.
    """
    global _auto_turns, _auto_woke, _auto_spent_said
    _auto_woke = False
    screen.install()
    remote.ensure_mirror()
    remote.set_busy(False)
    if session_pt is None:
        # No prompt_toolkit: nothing here can race a blocking `input()`, so both
        # a message and a remote line wait for the next Enter. They are printed
        # either way, which is the part that matters - the person can see there
        # is something to answer.
        _show_arrivals()
        _show_remote_notices()
        waiting = remote.take_line()
        if waiting:
            return _echo_remote(waiting)
        if _attacca_listening():
            from aetheris import attacca
            if attacca.look():
                # The same, for a turn started in the web app: shown before
                # `input()` blocks, or after the next Enter.
                return WEB_TURN
            if attacca.call_waiting():
                # Served before blocking, since nothing can interrupt `input()`;
                # a call that lands while it waits is served after the Enter.
                return IDLE_CALL
        if _size_changed():
            # The same goes for a resize: noticed only before `input()` blocks.
            return RESIZED
        due = _due_line()
        if due:
            # Without prompt_toolkit nothing can close `input()` once it is
            # waiting, so a task that falls due during it goes after the next
            # Enter; one already due goes now.
            _auto_woke = True
            print(f"{S.USER_CLR}{S.BOLD}❯{S.R} {_as_typed(due).splitlines()[0]}")
            return due
        remote.set_driver("terminal")
        with sidebar.aside():
            line = input(f"{S.USER_CLR}{S.BOLD}❯{S.R} ").strip()
        _auto_turns, _auto_spent_said = 0, False
        _auto_asked_by.clear()
        return line

    queued = tui.take_steered()
    if queued:
        # Sent while the last turn ran, and not read by it: the next prompt, at
        # once. What is half-typed since stays in the box (`tui.typed_ahead`).
        line = "\n".join(queued)
        print(f"{_prompt_message(shell=False)}{line}")
        _auto_turns, _auto_spent_said = 0, False
        _auto_asked_by.clear()
        remote.set_driver("terminal")      # typed here, whoever started that turn
        return line
    if channel.worked():
        # The turn that just ended did something - read a file, made a change,
        # ran a test - so it was not the loop this budget exists to stop. Only a
        # run of turns that came back with nothing done spends it. That is what
        # makes `CHANNEL_AUTO_TURN_MAX = 0` a reasonable thing to set: two agents
        # actually working can talk all day, and two agents only talking cannot.
        _auto_turns, _auto_spent_said = 0, False
    # Queued, not answered: there is no running application to exit out of until
    # `prompt_async` below is awaited. The watcher picks it up on its first poll,
    # which is what covers a question that landed in the gap between the last
    # turn ending and this prompt opening.
    _maybe_auto_turn(session_pt, _show_arrivals())
    _show_remote_notices()
    # `ANSI` lives behind the prompt_toolkit guard in `config`, so it is reached
    # the same way `main` reaches it rather than imported at module level.
    ANSI = config.ANSI
    # A callable, so prompt_toolkit asks again on every keystroke and the
    # banner appears with the `!` rather than on the next line.
    message = lambda: ANSI(_open_prompt())          # noqa: E731
    watcher = asyncio.ensure_future(_watch_channel(session_pt))
    tasks_watcher = asyncio.ensure_future(_watch_tasks(session_pt))
    startup_watcher = asyncio.ensure_future(_watch_startup())
    # `patch_stdout` is what lets the watcher print *above* the prompt rather
    # than through the middle of what is being typed.
    #
    # `raw=True` is not decoration. Without it prompt_toolkit sanitises what it
    # is handed - `Output.write` turns every ESC into `?` to stop stray cursor
    # movement corrupting its picture of the screen - so a coloured line
    # printed while a prompt is open arrives as `?[38;2;250;189;47m◆ …`. That
    # is every message from another agent and every notice from the remote, on
    # every platform; it was only ever noticed on Windows because that is where
    # somebody happened to be sitting when one arrived. What goes out this way
    # is colour and nothing else, which is exactly what `raw` is safe for.
    keep_prompt_intact = getattr(config, "patch_stdout", None)
    try:
        if keep_prompt_intact is None:
            line = await _typed_or_remote(session_pt, message)
        else:
            with keep_prompt_intact(raw=True):
                # Inside, not outside: `patch_stdout` replaces `sys.stdout` with
                # a proxy of its own, and the tee has to sit over *that* to
                # catch what is printed while the prompt is open. The recorder
                # goes under it, for the same reason.
                screen.install()
                remote.ensure_mirror()
                line = await _typed_or_remote(session_pt, message)
    finally:
        watcher.cancel()
        tasks_watcher.cancel()
        startup_watcher.cancel()
    if line is IDLE_CALL or line is RESIZED or line is WEB_TURN:
        return line           # not somebody arriving here
    if not _auto_woke:
        # Somebody is at the keyboard. Whatever the channel spent answering on
        # its own is forgiven, including an empty line - pressing Enter is how
        # you say "I am here" to a terminal that has stopped answering. Anything
        # still queued is theirs too: the model reads it this turn regardless,
        # through `turn_note` and its own cursor.
        _auto_turns, _auto_spent_said = 0, False
        _auto_asked_by.clear()
    return line


def _agents_command(rest: str) -> None:
    """`/agents`, and the three things a person can do to the board by hand."""
    # Split on the first word rather than matched with `startswith`: otherwise
    # `/agents saying hello` would be read as `say` and send "ing hello".
    verb, _, argument = rest.strip().partition(" ")
    verb, argument = verb.lower(), argument.strip()

    if verb in ("on", "off") and not argument:
        config.CHANNEL_ENABLED = verb == "on"
        agent_id = channel.join(_agent_label()) if config.CHANNEL_ENABLED else ""
        if not config.CHANNEL_ENABLED:
            channel.leave()
        _switch("/agents", verb, config.CHANNEL_ENABLED, "Agent channel",
                "this session appears on the board other agents here can see",
                on_note=f"This session is {agent_id or 'unregistered'}.",
                off_note="Other agents can no longer see this session, and its "
                         "claims are released.")
        return

    if verb == "defined":
        found, problems = agents.discover()
        print(f"  {S.BOLD}{S.ACCENT}Defined agents{S.R}")
        for agent in found.values():
            print(f"  {agent.name}  {S.MUTED}{agent.description}{S.R}")
            print(f"    {S.MUTED}tools: {', '.join(agent.tools) if agent.tools is not None else 'all'}"
                  f"  model: {agent.model or 'inherit'}  {agent.path}{S.R}")
        if not found:
            print(f"  {S.MUTED}none - add .md files to .claude/agents or ~/.claude/agents{S.R}")
        for problem in problems:
            print(f"  {S.WARN}⚠ {problem}{S.R}")
        print()
        return

    if verb == "say":
        if not argument:
            print(f"  {S.ERR}✗ Usage: /agents say <message>{S.R}\n")
            return
        ok, said = channel.send(argument)
        print(f"  {S.OK}✓ {said.capitalize()}.{S.R}\n" if ok
              else f"  {S.ERR}✗ Not sent: {said}.{S.R}\n")
        return

    if verb in ("plan", "goal"):
        # The shared goal is a project note, not a new field on the board:
        # `notes` is already per-project, already shared by everybody here, and
        # already announced in every one of their system prompts. A second
        # answer to "what are we all doing" would be a second answer waiting to
        # disagree with the first.
        note_id = str(config.CHANNEL_PLAN_NOTE or "plan")
        if argument:
            saved = notes.handle_write_note(note_id, argument)
            ok = not saved.startswith("[Error")
            print(f"  {S.OK}✓ {saved}{S.R} {S.MUTED}Every agent here can read it "
                  f"with read_note '{note_id}'.{S.R}\n" if ok
                  else f"  {S.ERR}✗ {saved}{S.R}\n")
            return
        body = notes.handle_read_note(note_id)
        if body.startswith("[Error") or body.startswith("[No note"):
            print(f"  {S.WARN}⚠ No shared plan yet.{S.R} {S.GRAY}"
                  f"/agents plan <what everybody here is working towards>{S.R}\n")
        else:
            print(f"  {S.BOLD}{S.ACCENT}The plan every agent here shares{S.R}")
            print(f"  {S.MUTED}note '{note_id}'{S.R}\n")
            print(_render_full(body))
            print()
        return

    if verb == "clear":
        # The board is shared, so this clears it for everybody here - which is
        # exactly why no tool reaches it. Same reasoning as `release`: the
        # person at the keyboard is the only one who can see every terminal.
        kind = argument.lower()
        if kind and kind not in ("dm", "direct", "dms", "everyone", "broadcast",
                                 "all"):
            print(f"  {S.ERR}✗ Usage: /agents clear [dm|everyone|all]{S.R}\n")
            return
        if kind == "all":
            kind = ""
        gone = channel.clear_messages(kind)
        _auto_asked_by.clear()
        what = {"dm": "direct message", "direct": "direct message",
                "dms": "direct message", "everyone": "broadcast",
                "broadcast": "broadcast"}.get(kind, "message")
        print(f"  {S.OK}✓ Cleared {gone} {what}{'' if gone == 1 else 's'} "
              f"from the board.{S.R} {S.MUTED}It is shared - they are gone for "
              f"every agent here.{S.R}\n" if gone
              else f"  {S.WARN}⚠ There was nothing to clear.{S.R}\n")
        return

    if verb == "release":
        target = argument
        if not target:
            print(f"  {S.ERR}✗ Usage: /agents release <path>{S.R}\n")
            return
        # The one way past another agent's claim, and deliberately not something
        # the model can reach: the person is the only one here who can see both
        # terminals and decide which of them should be holding the file.
        dropped = channel.force_release(target)
        print(f"  {S.OK}✓ Released {', '.join(dropped)}.{S.R}\n" if dropped
              else f"  {S.WARN}⚠ Nothing there is claimed: {target}{S.R}\n")
        return

    _show_agents()


def _switch(command: str, argument: str, now: bool, label: str, what: str,
            on_note: str = "", off_note: str = "", extra=()) -> bool | None:
    """One on/off command, worded and spaced like every other one.

    Three of these - `/autocommit`, `/autoverify`, `/deepthink` - already
    answered a bare `/x` by saying what the switch is for and where it stands,
    which is what somebody typing it wants to know. The other six answered with
    `✗ Usage: /x <on/off>` and nothing else: an error, for a command that was
    not wrong, with no hint of what it even switches. They also skipped the
    blank line every other command in this loop ends on, so the next prompt sat
    flush against the confirmation.

    Returns the new value, or None when nothing changed.
    """
    argument = (argument or "").strip().lower()
    # One of the switches `/set` now owns: still answered, and pointed there.
    setting = tui.SWITCHES.get(command)
    hint = (f"  {S.GRAY}↪ {command} is /set {setting} on|off now - that also keeps "
            f"it for the next session; {command} changes this one only.{S.R}"
            if setting else "")
    if argument in ("on", "off"):
        value = argument == "on"
        note = on_note if value else off_note
        print(f"  {S.INFO}✓ {label} is {'ON' if value else 'OFF'}.{S.R}"
              + (f"{S.MUTED} {note}{S.R}" if note else ""))
        if hint:
            print(hint)
        print()
        return value

    if argument:
        print(f"  {S.ERR}✗ '{argument}' is not on or off.{S.R}")
    print(f"  {S.INFO}{label} is {S.BOLD}{'ON' if now else 'OFF'}{S.R}"
          f"{S.MUTED} - {what}{S.R}")
    for line in extra:
        print(f"  {S.MUTED}{line}{S.R}")
    print(f"  {S.GRAY}Usage: {f'/set {setting} <on/off>' if setting else f'{command} <on/off>'}{S.R}")
    print()
    return None


_TDD_LABEL = "/tdd"


def _arm_tdd() -> None:
    """Lock this project's test files for the request that is about to run.

    "Make this test pass" is a request models answer by editing the test -
    deleting the assertion, or loosening it until it is true. Asking them not
    to does not work, for the same reason it does not work in a planning stage:
    a 4B model that is stuck will take the opening it is given. So the opening
    is closed at the dispatcher, through the permission rules that already sit
    there, and the model is told plainly what it may not touch and why.

    One request, not a mode. It lifts itself when the turn ends (including on
    an error), because a lock nobody remembers turning on is worse than no lock.
    """
    permissions.release(_TDD_LABEL)          # never stack two arms
    rules = [f"{tool}({pattern})"
             for pattern in verify.TEST_PATTERNS
             for tool in ("edit_file", "write_file", "delete_file", "copy_file",
                          "move_file")]
    permissions.hold("deny", rules, _TDD_LABEL)
    config.TDD_LOCK = True
    print(f"  {S.INFO}✓ /tdd armed for one request.{S.MUTED} The test files are "
          f"read-only; only the code under test can change. Auto-verify gets "
          f"{config.TDD_VERIFY_FAILURES} tries instead of "
          f"{llm_client.MAX_VERIFY_FAILURES}.{S.R}")


def _export_command(rest: str, messages: list[dict]) -> None:
    """`/export [filename]`: the conversation as markdown.

    `rest` comes off `user_input` and not off the lowercased line the commands
    are matched against. A filename is not a command, and taking it from there
    meant `/export Notes.MD` quietly wrote `notes.md` - on a case-sensitive
    filesystem that is a different file from the one that was asked for.
    """
    name = rest.strip()
    if not name:
        # `/export ` with a stray space used to name no file at all and report
        # `Export failed: ''` instead of exporting.
        name = f"export_{datetime.now().strftime('%Y%m%d_%H%M%S')}.md"
    parts = []
    for m in messages:
        if not isinstance(m, dict) or m.get("role") == "system":
            continue
        role_name = "User" if m.get("role") == "user" else "Assistant"
        content = m.get("content")
        if not isinstance(content, str):
            continue
        c = re.sub(r'<tool_call>.*?</tool_call>', '', content, flags=re.DOTALL)
        c = strip_thinking(c)
        if c:
            parts.append(f"### {role_name}\n\n{c}\n\n")
    try:
        # "x", as /copy has: `/export README.md` used to replace the README
        # with the conversation, and nothing said so.
        with open(name, "x", encoding="utf-8") as f:
            f.write("".join(parts))
        print(f"  {S.OK}✓ Conversation exported to {name}{S.R}\n")
    except FileExistsError:
        print(f"  {S.ERR}✗ {name} already exists - /export will not write over a file. "
              f"Give it another name.{S.R}\n")
    except Exception as e:
        print(f"  {S.ERR}✗ Export failed: {e}{S.R}\n")


def _system_command(rest: str, messages: list[dict]) -> None:
    """`/system <persona>` and `/system reset`: what goes in front of the prompt.

    Two things were wrong here, and both were about reading the line rather
    than about personas.

    `rest` comes off `user_input`, not off the lowercased `cmd` the commands are
    matched against. A persona is prose the person wrote for the model to read,
    and this is the only command whose whole argument is that - so it was the
    only one where lowercasing the line changed the meaning of what was stored:
    "You are a Korean tutor named Minji" became "you are a korean tutor named
    minji".

    And the system message is *composed*, not concatenated. Writing
    `persona + SYSTEM_PROMPT + summary` by hand left out the two blocks
    `_compose_system_prompt` adds - the memories marked important (5.15) and
    this project's note titles (5.16) - so setting a persona silently dropped
    both from the prompt until something else happened to rebuild it.
    `_refresh_system_prompt` carries the `<SUMMARY>` across on its own.
    """
    new_prompt = rest.strip()
    if not new_prompt:
        print(f"  {S.ERR}✗ Usage: /system <new prompt> or /system reset{S.R}\n")
        return

    config.CUSTOM_PERSONA = "" if new_prompt.lower() == "reset" else new_prompt
    _refresh_system_prompt(messages)
    if config.CUSTOM_PERSONA:
        print(f"  {S.INFO}✓ System prompt updated.{S.R}")
        print(f"  {S.WARN}⚠ To ensure the persona is applied correctly, please "
              f"clear the previous conversation with /clear.{S.R}\n")
    else:
        print(f"  {S.INFO}✓ System prompt reset to default.{S.R}")
        print(f"  {S.WARN}⚠ If the persona context from the previous conversation "
              f"remains, please clear the conversation history with /clear.{S.R}\n")


def _set_command(rest: str, messages: list[dict]) -> None:
    """`/set`: read and change a setting without editing `config.py`.

    `/set`              every setting, with the changed ones marked
    `/set NAME`         one of them
    `/set NAME value`   change it, for this session and the next
    `/set NAME default` put it back to what `config.py` says
    """
    name, _, value = rest.strip().partition(" ")
    if not name or not value.strip():
        _show_settings(name)
        return

    ok, detail = config.set_setting(name, value)
    if not ok:
        print(f"  {S.ERR}✗ {detail}{S.R}\n")
        return

    name = name.strip().upper()
    if name == "SANDBOX" and not config.SANDBOX:
        sandbox.release()           # Windows: put back the labels it changed
    print(f"  {S.OK}✓ {name} = {_fmt_setting(getattr(config, name))}{S.R} "
          f"{S.MUTED}({detail}){S.R}")
    # Some of them are part of the system prompt - NATIVE_TOOLS decides whether
    # the tool catalogue is in it at all - so it is rebuilt every time rather
    # than only for the ones somebody remembered to list here.
    _refresh_system_prompt(messages)
    if name == "KEYRING_ENABLED":
        _move_keys()
    # What the old on/off commands did beyond flipping the value, so that
    # `/set` is the whole of each and not a lesser spelling of it.
    if name == "AUTO_VERIFY" and config.AUTO_VERIFY:
        verify.reset()          # `on` after it turned itself off means "try again"
    if name == "PLANMODE" and config.PLANMODE and providers.current().drives_turns:
        from aetheris import attacca
        attacca.plan_anew()
    # A remote that is open was started from the settings as they were. Moving
    # the port is the one somebody actually types mid-session, and a `/set`
    # that quietly did nothing until the next restart would read as broken.
    if name.startswith("REMOTE_"):
        try:
            changed = remote.reconfigure()
        except Exception as e:
            print(f"  {S.ERR}✗ The remote could not move there: {e}{S.R}\n")
            return
        if changed.get("rebound"):
            print(f"  {S.INFO}◆ The remote moved, so its link changed. The old "
                  f"one no longer opens anything.{S.R}")
            for line in _remote_lines():
                print(f"  {S.MUTED}{line}{S.R}")
    print()


def _move_keys() -> None:
    """`/set KEYRING_ENABLED`: put the saved keys where the setting now says.

    Now, not at whatever saves next. A keyring switched off in a session that
    then saved nothing would start the next one keyless, its keys in a keyring
    it no longer reads.
    """
    if config.KEYRING_ENABLED and keystore.switched_off():
        print(f"  {S.WARN}⚠ {keystore.ENV_VAR}=off is set in the environment, and "
              f"it still keeps the keyring off.{S.R}")
        return
    if config.KEYRING_ENABLED and not keystore.available():
        why = keystore.trouble() or f"there is no keyring to use here ({keystore.INSTALL_HINT})"
        print(f"  {S.WARN}⚠ Keys stay in {providers.CONFIG_PATH}: {why}.{S.R}")
        return
    try:
        providers.save_state()
    except OSError as error:
        print(f"  {S.ERR}✗ The saved keys could not be moved: {error}{S.R}")
        return
    print(f"  {S.MUTED}◆ Saved keys are kept in {providers.key_home()} now.{S.R}")


def _remote_lines() -> list:
    """What `/remote` says about a door that is already open."""
    if not remote.running():
        return ["│ /remote on opens it here; /remote on lan opens it to this "
                "machine's network as well.",
                "╰─ the token is made when it opens, is never saved, and dies "
                "with it."]
    state = remote.status()
    seen = ("nobody has opened it yet" if not state["seen"]
            else f"last read {channel.ago(state['seen'])}")
    rows = [f"│ bound to {state['host']}:{state['port']} - {seen}"]
    if state["scope"] == "lan":
        rows.append(f"│ {S.WARN}⚠ open to every machine that can reach yours{S.MUTED}"
                    + ("" if state["pairing"] else ", and the link is all it takes"))
    if state["pairing"]:
        rows.append(f"│ a browser must also type a code shown here before it can "
                    f"drive anything ({state['paired']} paired)")
    if state["clients"]:
        who = ", ".join(row["address"] for row in remote.clients()[:4])
        rows.append(f"│ opened from {who}")
    if state["refused"]:
        rows.append(f"│ refused for wrong tokens: {', '.join(state['refused'])}")
    if state["queued"]:
        rows.append(f"│ {state['queued']} line(s) typed there, waiting for this prompt")
    rows.append("╰─ open this, and whoever holds it is at this prompt:")
    rows += [f"   {url}" for url in state["urls"]]
    rows.append(f"   {'/remote qr shows it as something a camera can read.'}")
    return rows


def _open_saved_remote() -> None:
    """Re-open the door for somebody who left it open in `settings.json`.

    A new token every time, printed every time. `REMOTE_ENABLED` is a standing
    answer to "should this session be reachable", not a saved key - there is
    no saved key.
    """
    if not config.REMOTE_ENABLED or remote.running():
        return
    try:
        remote.start()
    except Exception as e:
        print(f"  {S.WARN}⚠ Remote control is on in your settings but could not "
              f"start: {e}{S.R}\n")
        return
    print(f"  {S.INFO}◆ Remote control is on.{S.R}")
    for line in _remote_lines():
        print(f"  {S.MUTED}{line}{S.R}")
    print()


def _show_remote_qr() -> None:
    """`/remote qr`: the link as something a camera can read.

    Forty-three random characters is not a thing anybody types into a phone,
    and a link that is hard to open is a feature that goes unused. The last
    address is the one drawn - on `lan` that is the one a phone can actually
    reach, which is the whole point of pointing a phone at it.
    """
    if not remote.running():
        print(f"  {S.ERR}✗ Nothing is open to scan.{S.MUTED} {S.ACCENT}/remote on"
              f"{S.GRAY} first.{S.R}\n")
        return
    link = remote.status()["urls"][-1]
    if not qr.fits(link):
        print(f"  {S.WARN}⚠ That link is too long to draw.{S.R}\n  {link}\n")
        return
    print()
    print(qr.render(link, colour=bool(S.R)))
    print(f"\n  {S.MUTED}{link}{S.R}")
    if remote.status()["pairing"]:
        print(f"  {S.MUTED}Scanning it opens the page; driving the session also "
              f"needs the code this terminal prints when the page asks.{S.R}")
    print()


def _remote_command(rest: str) -> None:
    """`/remote`: the one door into this session, and whether it is open.

    On is a deliberate act every time. What it opens is not a view of the
    session but the session itself - the link types lines, and a line can be
    `!rm -rf ~` - so the switch says so, the LAN case says it louder, and
    neither the port nor the token survives the process.
    """
    verb, _, argument = rest.strip().partition(" ")
    verb, argument = verb.lower(), argument.strip().lower()

    if verb in ("qr", "code"):
        _show_remote_qr()
        return

    if verb == "forget":
        dropped = remote.forget_sessions()
        print(f"  {S.INFO}✓ {dropped or 'No'} paired browser"
              f"{'' if dropped == 1 else 's'} dropped.{S.MUTED} The link still "
              f"works; whoever opens it has to be told a new code.{S.R}\n")
        return

    wide = argument in ("lan", "network")
    # Open on this machine only, and now asked for on the network: it moves, as
    # it does for `/set REMOTE_PORT`. Not the other way round for a bare
    # `/remote on`, which is also how the link is asked for again.
    moving = verb == "on" and wide and remote.running() and remote.status()["scope"] != "lan"
    if moving:
        remote.stop()
    if verb == "on" and not remote.running():
        try:
            remote.start("lan" if wide else "")
        except Exception as e:
            if moving:
                config.REMOTE_ENABLED = False
            print(f"  {S.ERR}✗ The remote could not be opened{' to the network, and is closed now' if moving else ''}"
                  f": {e}{S.R}\n")
            return
    elif verb == "off":
        remote.stop()

    chosen = _switch(
        "/remote", verb, remote.running(), "Remote control",
        "this session can be driven from a browser: the transcript, the prompt, "
        "and the approvals that would otherwise wait for a keystroke",
        on_note="Whoever opens the link is at this prompt, with everything it "
                "can do.",
        off_note="The port is closed and the token is gone. A link already open "
                 "stops working.",
        extra=_remote_lines())
    if chosen is not None:
        config.REMOTE_ENABLED = remote.running()
    if verb == "on" and remote.running():
        if moving:
            print(f"  {S.INFO}◆ The remote moved, so its link changed. The old "
                  f"one no longer opens anything.{S.R}")
        for line in _remote_lines():
            print(f"  {S.MUTED}{line}{S.R}")
        print()


def _vm_command(rest: str) -> None:
    """`/vm`: what the Python scratch process is holding, and how to clear it.

    The VM keeps a namespace across a whole session and lives in a directory of
    its own, so both are things a person may reasonably want to see or empty
    without having to ask the model to do it for them.
    """
    verb = rest.strip().lower()
    state = vm.state()

    if verb in ("reset", "clear"):
        result = vm.run("pass", reset=True)
        print(f"  {S.OK}✓ The Python VM is empty again.{S.R}\n" if not result.get("crashed")
              else f"  {S.ERR}✗ {result['crashed']}.{S.R}\n")
        return

    if verb in ("stop", "off"):
        vm.shutdown()
        print(f"  {S.INFO}✓ The Python VM was stopped.{S.MUTED} The next "
              f"run_python starts a new one.{S.R}\n")
        return

    print()
    print(f"  {S.BOLD}{S.ACCENT}Python VM{S.R}")
    print(f"  {_hr(width=44)}")
    if not state["alive"]:
        print(f"  {S.MUTED}not running{S.R} {S.GRAY}- the next run_python starts it{S.R}")
    else:
        print(f"  {S.OK}running{S.R}  {S.GRAY}{state['calls']} call(s), "
              f"up {state['age']:.0f}s{S.R}")
    print(f"  {S.GRAY}scratch directory:{S.R} {state['directory']}")
    print(f"  {S.GRAY}per call:{S.R} {config.VM_TIMEOUT}s, "
          f"{config.VM_OUTPUT_CHARS} chars of output"
          + (f", {config.VM_MEMORY_MB}MB" if os.name != "nt" else ""))
    print(f"  {S.ACCENT}/vm reset{S.R} {S.GRAY}empties it, {S.ACCENT}/vm stop{S.GRAY} "
          f"ends the process{S.R}\n")


def _show_agents() -> None:
    """The board: who is here, what they are holding, and what has been said."""
    if not config.CHANNEL_ENABLED:
        print(f"  {S.WARN}⚠ The agent channel is off.{S.MUTED} "
              f"{S.ACCENT}/agents on{S.GRAY} turns it back on.{S.R}\n")
        return
    here = channel.agents()
    mine = channel.me()
    print()
    print(f"  {S.BOLD}{S.ACCENT}Agents in {channel.workspace()}{S.R}")
    print(f"  {_hr(width=44)}")
    if not here:
        print(f"  {S.GRAY}nobody, not even this session{S.R}")
    for record in here:
        who = f"{record['id']} (you)" if record["id"] == mine else record["id"]
        holds = ", ".join(record.get("holds") or []) or "nothing"
        print(f"  {S.ACCENT}{who:12}{S.R} {S.WHITE}{record.get('label') or '?'}{S.R}")
        print(f"  {' ' * 12} {S.MUTED}started {channel.ago(record.get('started'))}, "
              f"holding {holds}{S.R}")
    recent = channel.read_board()["messages"][-6:]
    if recent:
        print()
        print(f"  {S.BOLD}{S.ACCENT}Recently said{S.R}")
        print(f"  {_hr(width=44)}")
        for entry in recent:
            print(f"  {S.MUTED}{channel.ago(entry.get('at')):>8}{S.R} "
                  f"{S.GRAY}{channel.describe(entry)}{S.R}")
    print(f"\n  {S.GRAY}/agents say <text> to talk to them, /agents release "
          f"<path> to take a file back.{S.R}\n")



# ---------------------------------------------------------------------------
# the slash commands
# ---------------------------------------------------------------------------
#
# Each was a branch of `main`'s loop, which made that loop nine hundred lines
# long. Now each is a handler, tried in the order of `_COMMANDS` - which is the
# order the branches were in, and still matters: `/skills` before `/skill`,
# `/sessions` before `/load`, `/tdd` last. A handler returns `_HANDLED` (back to
# the prompt), `_LEAVE` (quit), or a `_Next` - the line and command to go on
# with, for the three that fall through: `/sessions` into `/load`, an MCP prompt
# into a message, `/tdd <request>` into its request.


class _Chat:
    """What the commands read and change of the loop's state."""

    def __init__(self, messages, session_id, mcp_servers):
        self.messages = messages
        self.session_id = session_id
        self.mcp_servers = mcp_servers


class _Next(tuple):
    """(user_input, cmd) to carry on with after a command that falls through."""

    def __new__(cls, user_input, cmd):
        return super().__new__(cls, (user_input, cmd))


_HANDLED = object()
_LEAVE = object()


async def _cmd_usage(chat, user_input: str, cmd: str):
    if providers.current().drives_turns:
        from aetheris import attacca
        attacca.show_usage()
    else:
        display_usage_graph(chat.messages)
    return _HANDLED


async def _cmd_doctor(chat, user_input: str, cmd: str):
    from aetheris import doctor
    # Off the loop: the provider probe can take its full timeout.
    print(doctor.render(await asyncio.to_thread(doctor.checks)))
    return _HANDLED


async def _cmd_help(chat, user_input: str, cmd: str):
    arg = user_input[len("/help"):].strip().lower()
    if arg not in ("", "all"):
        print(f"  {S.ERR}✗ Usage: /help [all]{S.R}\n")
        return _HANDLED
    _show_help(everything=arg == "all")
    return _HANDLED


async def _cmd_clear(chat, user_input: str, cmd: str):
    # Said after the screen is wiped below, or nobody would ever see it.
    ended = hooks.run_event("SessionEnd", {"reason": "clear"})
    config.LOADED_MCP_SERVERS.clear()
    hooks.current_session = hooks.session_id = ""
    started = hooks.session_start("clear")
    chat.messages = [{"role": "system", "content": _compose_system_prompt()}]
    chat.session_id = None
    config.SESSION_TITLE = ""
    # A cleared conversation here is a new one there, too: Attacca
    # keeps its own context, and the old session would remember it all.
    config.ATTACCA_SESSION = ""
    config.ATTACCA_CURSOR = 0
    config.ATTACCA_JOB = ""
    config.token_history.clear()
    config.turn_index = 0
    config.LOADED_SKILLS.clear()
    config.TODOS.clear()
    sidebar.CHANGED.clear()
    rewind.forget()
    transcript.reset()
    # The new conversation knows nothing of what the old one computed, so
    # what the Python VM held and wrote goes with it.
    vm.remove_scratch()
    # The prompt was just rebuilt for an empty set of loaded servers,
    # so what it was built for has to move with it - otherwise the next
    # message sees a difference that is not there and rebuilds again.
    chat.mcp_servers = sorted(config.LOADED_MCP_SERVERS)
    print("\033[2J\033[H", end="")
    _welcome()
    hooks.say(ended)
    hooks.say(started)
    _report_usage(chat.messages)
    print(f"  {S.OK}✓ Conversation and usage cleared.{S.R}\n")
    return _HANDLED


async def _cmd_models(chat, user_input: str, cmd: str):
    provider = providers.current()
    print(f"\n  {S.BOLD}{S.ACCENT}{provider.label} Models{S.R}")
    print(f"  {_hr(width=50)}")
    try:
        available = provider.list_models()
        if not available:
            print(f"  {S.WARN}\u26a0 None found.{S.R}")
        for i, entry in enumerate(available, 1):
            marker = f" {S.OK}\u25c0 current{S.R}" if entry["name"] == config.MODEL else ""
            detail = f"  {S.GRAY}({entry['detail']}){S.R}" if entry.get("detail") else ""
            print(f"  {S.ACCENT}{i:3}.{S.R} {S.WHITE}{entry['name']}{S.R}{detail}{marker}")
    except Exception as e:
        connect._print_problem("Failed to list models", e)
    print()
    return _HANDLED


async def _cmd_model(chat, user_input: str, cmd: str):
    provider = providers.current()
    print(f"\n  {S.GRAY}provider{S.R}  {S.WHITE}{provider.label}{S.R}")
    print(f"  {S.GRAY}model{S.R}     {S.WHITE}{config.MODEL}{S.R}\n")
    connect.run(provider.name)
    return _HANDLED


async def _cmd_connect(chat, user_input: str, cmd: str):
    connect.run(user_input.split(" ", 1)[1].strip() if " " in user_input else "")
    _refresh_system_prompt(chat.messages)
    return _HANDLED


def _session_title(session_id: str) -> str:
    return next((title for sid, title, _ in list_sessions() if sid == session_id), "")


def _delete_saved(chat, query: str) -> None:
    """`/sessions delete [title]`: pick one, say yes, and its file is gone."""
    picked = _pick_session(chat.session_id, query, verb="Delete")
    if not picked:
        return
    shown = _session_title(picked) or picked
    if picked == chat.session_id:
        print(f"  {S.WARN}⚠ '{shown}' is the conversation you are in.{S.GRAY} "
              f"/clear or /load another one first; deleting it here would only "
              f"have it saved again with the next message.{S.R}\n")
        return
    answer = connect._ask(
        f"  {S.WARN}Delete{S.R} {S.WHITE}{shown}{S.R}{S.MUTED}? It cannot be "
        f"brought back. (y/N){S.R} {S.INFO}›{S.R} ",
        title="Delete a saved session",
        options=[("y", "Delete it"), ("n", "Keep it")])
    if str(answer).strip().lower() not in ("y", "yes"):
        if not isinstance(answer, connect.Cancelled):
            print(f"  {S.GRAY}Kept.{S.R}\n")
        return
    if delete_session(picked):
        same = shown == picked      # an id named after its title says it once
        print(f"  {S.OK}✓ Deleted:{S.R} {S.WHITE}{shown}{S.R}"
              f"{'' if same else f' {S.MUTED}({picked}){S.R}'}\n")
    else:
        print(f"  {S.ERR}✗ There is no saved session '{picked}' any more.{S.R}\n")


def _rename_saved(chat, query: str) -> None:
    """`/sessions rename [title]`: pick one and give it a new title."""
    picked = _pick_session(chat.session_id, query, verb="Rename")
    if not picked:
        return
    shown = _session_title(picked) or picked
    wanted = connect._ask(
        f"  {S.INFO}New title for{S.R} {S.WHITE}{shown}{S.R} {S.GRAY}(Enter "
        f"keeps it){S.R} {S.INFO}›{S.R} ", title="Rename a saved session")
    if not tidy_title(wanted):
        if not isinstance(wanted, connect.Cancelled):
            print(f"  {S.GRAY}Kept as it was.{S.R}\n")
        return
    if picked == chat.session_id:
        # The open one is `/title`'s: the title on screen moves with the file.
        chat.session_id = rename_session(chat.session_id, wanted)
        new_id = chat.session_id
    else:
        new_id = retitle_saved(picked, wanted)
    if new_id:
        print(f"  {S.OK}✓ Renamed:{S.R} {S.WHITE}{tidy_title(wanted)}{S.R} "
              f"{S.MUTED}({new_id}){S.R}\n")
    else:
        print(f"  {S.ERR}✗ That session could not be renamed.{S.R}\n")


async def _cmd_sessions(chat, user_input: str, cmd: str):
    rest = user_input.partition(" ")[2].strip()
    verb, _, query = rest.partition(" ")
    if verb.lower() in ("delete", "rm"):
        _delete_saved(chat, query.strip())
        return _HANDLED
    if verb.lower() == "rename":
        _rename_saved(chat, query.strip())
        return _HANDLED
    # One step: the list asks which to open, and the answer goes on to
    # `/load` below as if it had been typed there.
    picked = _pick_session(chat.session_id, rest)
    if not picked:
        return _HANDLED
    user_input = f"/load {picked}"
    cmd = user_input.lower()
    return _Next(user_input, cmd)


async def _cmd_load(chat, user_input: str, cmd: str):
    parts = user_input.split(" ", 1)
    if len(parts) < 2 or not parts[1].strip():
        print(f"  {S.ERR}✗ Usage: /load <id or title>{S.GRAY} - or /sessions "
              f"to pick from the list{S.R}\n")
        return _HANDLED
    query = parts[1].strip()
    matches = find_sessions(query)
    if len(matches) > 1:
        _show_ambiguous(query, matches, "Re-run /load with one of the ids above.")
        return _HANDLED
    sid = matches[0][0] if matches else query
    loaded = load_session(sid)
    if loaded:
        chat.messages = _adopt_session(loaded)
        chat.session_id = sid
        label = config.SESSION_TITLE or sid
        # From the top, as `--resume` draws it: below whatever this
        # screen already held, the loaded conversation read as a
        # continuation of the one it replaced.
        _clear_screen()
        _welcome()
        print(f"  {S.OK}✓ Loaded session: {label} (Model: {config.MODEL}){S.R}\n")
        _draw_loaded(chat.messages)
    else:
        print(f"  {S.ERR}✗ Session not found: {sid}{S.R}\n")
    return _HANDLED


async def _cmd_title(chat, user_input: str, cmd: str):
    parts = user_input.split(" ", 1)
    new_title = parts[1].strip() if len(parts) > 1 else ""
    if not new_title:
        shown = config.SESSION_TITLE or f"{S.GRAY}(untitled){S.R}"
        print(f"\n  {S.GRAY}title{S.R}  {S.WHITE}{shown}{S.R}")
        print(f"  {S.GRAY}id{S.R}     {S.WHITE}{chat.session_id or '(not saved yet)'}{S.R}")
        print(f"  {S.GRAY}Rename with /title <new title>{S.R}\n")
        return _HANDLED
    if not tidy_title(new_title):
        print(f"  {S.ERR}✗ That title is empty.{S.R}\n")
        return _HANDLED
    chat.session_id = rename_session(chat.session_id, new_title)
    where = chat.session_id or "saved on next message"
    print(f"  {S.OK}✓ Session titled: {config.SESSION_TITLE}{S.R}"
          f"{'' if where == config.SESSION_TITLE else f' {S.MUTED}({where}){S.R}'}\n")
    return _HANDLED


async def _cmd_fork(chat, user_input: str, cmd: str):
    """`/fork [title]`: carry on in a copy, and leave the conversation so far saved as it is.

    For trying a different approach without losing the one that was working:
    the original keeps its file and its title, and `/load` goes back to it.
    The files on disk are not copied - a fork is of the conversation only.
    """
    if not config.SAVE_CHAT_HISTORY:
        print(f"  {S.WARN}⚠ Sessions are not being saved (/set SAVE_CHAT_HISTORY on), "
              f"so there is nothing to fork from.{S.R}\n")
        return _HANDLED
    if config.ATTACCA_SESSION:
        print(f"  {S.WARN}⚠ This conversation lives in an Attacca session, which "
              f"cannot be copied from here.{S.R}\n")
        return _HANDLED
    if not any(m.get("role") != "system" for m in chat.messages):
        print(f"  {S.GRAY}Nothing has been said yet - there is nothing to fork.{S.R}\n")
        return _HANDLED
    wanted = tidy_title(user_input[len("/fork"):])
    original_id = save_session(chat.messages, chat.session_id)
    original_title = config.SESSION_TITLE
    config.SESSION_TITLE = wanted or (f"{original_title} (fork)" if original_title else "")
    hooks.session_id = ""                # a fork is a conversation of its own from here
    chat.session_id = save_session(chat.messages, None)
    shown = config.SESSION_TITLE or chat.session_id
    print(f"  {S.OK}✓ Forked:{S.R} {S.WHITE}now in {shown}{S.R} {S.MUTED}({chat.session_id}){S.R}")
    print(f"  {S.GRAY}The original is saved as it was - {S.ACCENT}/load {original_id}"
          f"{S.GRAY} goes back to it. Files on disk are shared, not copied.{S.R}\n")
    return _HANDLED


async def _cmd_update(chat, user_input: str, cmd: str):
    update.run(connect._ask)
    return _HANDLED


async def _cmd_changelog(chat, user_input: str, cmd: str):
    update.changelog()
    return _HANDLED


_restart = None                 # the session `cli` starts again in: "" for a new one
_handed = ""                    # and what that start is told (`_handed_over`)


_HANDED_OVER = "AETHERIS_RESTARTED"      # what `/restart` tells the program it starts
_restored_providers = False     # /restore replaced them: the next start is to use its own


def _handed_over() -> dict:
    """What this session has that is in no file, for the program after it.

    Above all the switches changed for this session only: approvals turned back
    on with `/automode off` were off again after a restart, where the saved
    setting says so.
    """
    saved = {**config.defaults(), **config.saved_settings()}
    # The one in use, not the one last chosen: that may be another window's, read
    # from the file since, and the conversation would go to it and be billed.
    provider = providers.current()
    return {"settings": {name: value for name, value in config.settable().items()
                         if value != saved[name]},
            "provider": None if _restored_providers else [provider.name, provider.model],
            "persona": config.CUSTOM_PERSONA,       # in no file while nothing was said
            "title": config.SESSION_TITLE,
            "dirs": config.ADDED_DIRS,
            "checkpoints": checkpoint._MINE,        # whose writes /undo takes back
            "head": _session_start_head}            # what /diff counts from


def _take_over() -> None:
    """Go on from what `/restart` handed over, if it did. Never raises."""
    global _session_start_head
    handed = os.environ.pop(_HANDED_OVER, "")
    if not handed:
        return
    try:
        handed = json.loads(handed)
        for name, value in handed["settings"].items():
            if name in config.settable():
                value, problem = config.parse_setting(name, value)
                if problem:
                    config.SETTINGS_PROBLEMS.append(
                        f"{name} was not carried over the restart ({problem})")
                else:
                    setattr(config, name, value)
        # In memory only: another window may have saved a choice of its own.
        if handed["provider"]:
            name, model = handed["provider"]
            providers.load_state()["active"] = name
            if model:
                providers.settings_for(name)["model"] = model
        config.CUSTOM_PERSONA, config.SESSION_TITLE = handed["persona"], handed["title"]
        config.ADDED_DIRS[:] = handed["dirs"]
        checkpoint._MINE = handed["checkpoints"]
        _session_start_head = handed["head"]
    except Exception as error:
        # For the banner: what is printed now is wiped before it.
        config.SETTINGS_PROBLEMS.append("not everything was carried over the restart: "
                                        f"{type(error).__name__}: {error}")


def _is_saved(messages: list, session_id: str) -> bool:
    """Whether the session's file holds these messages: a failed save only says so."""
    held = load_session(session_id)
    return isinstance(held, dict) and held.get("messages") == json.loads(
        json.dumps(config.repair_messages(messages)))


def _lost_by_restart(chat) -> list:
    """What `/restart` would end and not bring back, in words."""
    counted = [(len(background.running()), "running job"),
               (len(shell_session.active()), "open shell"),
               (len(scheduler.tasks()), "loop or scheduled prompt")]
    lost = [f"{count} {what}{'s' if count > 1 else ''}" for count, what in counted if count]
    if remote.running():
        lost.append("the remote's link")
    if config.TDD_LOCK:
        lost.append("the /tdd that is armed")
    if len(chat.messages) > 1:
        if not config.SAVE_CHAT_HISTORY:
            lost.append("this conversation, which is not being saved")
        elif not _is_saved(chat.messages, chat.session_id):
            lost.append("the last of this conversation, which could not be saved")
    return lost


async def _cmd_restart(chat, user_input: str, cmd: str):
    """Leave, and have `cli` start the program again in this conversation."""
    global _restart, _handed
    try:
        os.getcwd()
    except OSError:
        print(f"  {S.ERR}✗ The folder this works in is gone, so it cannot start there "
              f"again.{S.R}\n")
        return _HANDLED
    if len(chat.messages) > 1:
        chat.session_id = save_session(chat.messages, chat.session_id)
    lost = _lost_by_restart(chat)
    if lost:
        answer = connect._ask(f"  {S.WARN}This ends {', '.join(lost)}.{S.R} "
                              f"{S.INFO}Restart anyway? (y/N) ›{S.R} ")
        if (answer or "").strip().lower() not in ("y", "yes"):
            if not isinstance(answer, connect.Cancelled):
                print(f"  {S.GRAY}Not restarted.{S.R}\n")
            return _HANDLED
    # Only one that has a file: the next would look for a name like it.
    _restart = chat.session_id if chat.session_id and load_session(chat.session_id) else ""
    _handed = json.dumps(_handed_over())
    _shut_down()
    print(f"\n  {S.GRAY}Restarting...{S.R}\n")
    return _LEAVE


async def _cmd_context(chat, user_input: str, cmd: str):
    _context(user_input[len("/context"):])
    return _HANDLED


async def _cmd_effort(chat, user_input: str, cmd: str):
    _effort(user_input[len("/effort"):])
    return _HANDLED


async def _cmd_copy(chat, user_input: str, cmd: str):
    _copy(chat.messages, user_input[len("/copy"):].strip())
    return _HANDLED


async def _btw_panel(messages: list, question: str) -> tuple:
    """Answer `question` in a panel of its own, then put the screen back.

    The answer is not streamed into the scrollback like a turn's: it is
    gathered quietly and drawn boxed, and once dismissed the rows from before
    it are drawn again, so what stays on screen is the conversation and a
    one-line trace that an aside was asked. From a remote, or with no keyboard
    to wait on, the panel is left where it is.

    Returns (answer, kept): `kept` when the person pressed `f` to keep the
    aside in the conversation rather than dismiss it - the screen is put back
    either way, and `_cmd_btw` adds it.
    """
    rows_before = screen.snapshot()
    reached: list = []
    sys.stdout.write(f"  {S.ACCENT}✻{S.R} {S.GRAY}/btw - answering on the side…{S.R}")
    sys.stdout.flush()
    try:
        # Quietly: the reply, its reasoning and its token line go nowhere.
        # The panel is what shows it.
        with contextlib.redirect_stdout(io.StringIO()):
            answer = await llm_client.side_question(messages, question,
                                                    reached_out=reached)
    finally:
        sys.stdout.write("\r\033[K")
        sys.stdout.flush()
    answer = llm_client.strip_thinking(answer)
    waits = not remote.driven() and sys.stdin is not None and sys.stdin.isatty()
    for row in tui.btw_panel(question, answer, reached, dismiss=waits):
        print(row)
    print()
    if not waits:
        return answer, False
    pressed = await asyncio.to_thread(tui.wait_for_panel_key)
    if not pressed:
        return answer, False
    mirrored, sys.stdout = sys.stdout, remote.unmirrored_stdout()
    try:
        screen.restore(rows_before, screen.beneath(sys.stdout))
        sys.stdout.flush()
    finally:
        sys.stdout = mirrored
    if pressed == "keep":
        return answer, True
    print(f"  {S.MUTED}↳ /btw answered on the side - not kept in the "
          f"conversation{S.R}\n")
    return answer, False


def _keep_aside(chat, question: str, answer: str) -> None:
    """`f` on a `/btw` panel: the aside joins the conversation as a turn of its own.

    The question as it was asked and the answer as it was given - without the
    note that told the model it was an aside, since from here on it is not
    one. Drawn the way a turn is, so the screen and the history agree.
    """
    pair = [{"role": "user", "content": question},
            {"role": "assistant", "content": answer or "(no answer)"}]
    chat.messages.extend(pair)
    with transcript.paused():
        _replay_messages(pair, record=False)
    print(f"  {S.MUTED}↳ /btw kept - the next turn sees it{S.R}\n")


async def _cmd_btw(chat, user_input: str, cmd: str):
    global _stoppable
    question = user_input[len("/btw"):].strip()
    if not question:
        print(f"  {S.ERR}✗ Usage: /btw <question>{S.R}\n")
        return _HANDLED
    if mcp_client.startup_pending():
        _finish_mcp_startup(chat.messages)      # it is a request with the turn's tools
    if providers.current().drives_turns:
        print(f"  {S.WARN}⚠ Attacca answers inside its own conversation, so a "
              f"question there would be kept. Ask it as a message.{S.R}\n")
        return _HANDLED
    # Its own bar in /usage: it was paid for, and it is not the turn
    # before it.
    config.next_turn()
    transcript.start(user_input)
    leaving = False
    _stoppable = True
    try:
        answer, kept = await _btw_panel(chat.messages, question)
        if kept:
            _keep_aside(chat, question, answer)
        # Saved now, not with the next message: the aside is in the record
        # Ctrl+O and `/load` draw from, and leaving straight after it used to
        # lose it. Only once there is a conversation to save, so an aside
        # asked first thing does not leave a file for an empty session.
        if any(m.get("role") != "system" for m in chat.messages):
            chat.session_id = save_session(chat.messages, chat.session_id)
    except (KeyboardInterrupt, asyncio.CancelledError) as pressed:
        leaving = _interrupted(pressed)
        await _absorb_cancel()
        _say_stopped(leaving)
    except Exception as e:
        print()
        connect._print_problem("Error", e)
    finally:
        _stoppable = False
    if leaving:
        _leave(chat.session_id)
        return _LEAVE
    return _HANDLED


async def _cmd_compact(chat, user_input: str, cmd: str):
    global _stoppable
    focus = user_input[len("/compact"):].strip()
    if providers.current().drives_turns:
        print(f"  {S.WARN}⚠ Attacca keeps its own context; there is nothing here "
              f"to compact.{S.R}\n")
        return _HANDLED
    if mcp_client.startup_pending():
        _finish_mcp_startup(chat.messages)
    from aetheris import context
    # Its own bar in /usage, as /btw has: the summary is a request of its own.
    config.next_turn()
    transcript.start(user_input)
    leaving = False
    _stoppable = True
    try:
        done = await context.compact(chat.messages, focus=focus)
        if done is None:
            print(f"  {S.WARN}⚠ Nothing was compacted - the conversation is empty, "
                  f"or the summary failed.{S.R}\n")
        else:
            chat.session_id = save_session(chat.messages, chat.session_id)
            print(f"  {S.OK}✓ Compacted:{S.R} {S.WHITE}~{done['before']:,} → "
                  f"~{done['after']:,} tokens{S.R} {S.MUTED}({done['pairs']} exchanges "
                  f"summarised into the system prompt, the last {done['kept']} kept "
                  f"as they were){S.R}\n")
    except (KeyboardInterrupt, asyncio.CancelledError) as pressed:
        leaving = _interrupted(pressed)
        await _absorb_cancel()
        _say_stopped(leaving)
    except Exception as e:
        print()
        connect._print_problem("Error", e)
    finally:
        _stoppable = False
    if leaving:
        _leave(chat.session_id)
        return _LEAVE
    return _HANDLED


async def _cmd_rewind(chat, user_input: str, cmd: str):
    chat.session_id = _rewind(chat.messages, user_input[len("/rewind"):].strip(),
                                 chat.session_id)
    return _HANDLED


async def _cmd_autotitle(chat, user_input: str, cmd: str):
    chosen = _switch(
        "/autotitle", user_input[len("/autotitle"):], config.AUTO_TITLE,
        "Auto session titling",
        "the model names a new session after its first exchange",
        on_note="New sessions are named for you; /title renames one.",
        off_note="New sessions stay untitled until you name them with /title.")
    if chosen is not None:
        config.AUTO_TITLE = chosen
    return _HANDLED


async def _cmd_automode(chat, user_input: str, cmd: str):
    chosen = _switch(
        "/automode", user_input[len("/automode"):], config.AUTO_ALLOW,
        "Automode",
        "every guarded tool runs without stopping to ask you first",
        on_note="Tools run without asking. /perms is the finer-grained way.",
        off_note="Every guarded tool waits for your approval again.")
    if chosen is not None:
        config.AUTO_ALLOW = chosen
    return _HANDLED


async def _cmd_mode(chat, user_input: str, cmd: str):
    wanted = user_input[len("/mode"):].strip()
    if wanted:
        try:
            modes.set_mode(wanted)
        except ValueError as problem:
            print(f"  {S.ERR}✗ {problem}{S.R}\n")
            return _HANDLED
        print(f"{modes.status_line()}\n")
        return _HANDLED
    now = modes.current()
    print(f"  {S.INFO}Mode is {S.BOLD}{now}{S.R}"
          f"{S.GRAY} - Shift+Tab at the prompt moves to the next one{S.R}")
    for name in modes.MODES:
        mark = f"{S.OK}●{S.R}" if name == now else f"{S.MUTED}○{S.R}"
        print(f"  {mark} {S.WHITE}{name:<13}{S.R}{S.MUTED}{modes.ABOUT[name]}{S.R}")
    print(f"  {S.GRAY}Usage: /mode <name> - for this session only{S.R}\n")
    return _HANDLED


async def _cmd_fullcontent(chat, user_input: str, cmd: str):
    chosen = _switch(
        "/fullcontent", user_input[len("/fullcontent"):],
        config.RETURN_ALL_FILE_CONTENT, "Full content",
        "a file or page reaches the model whole rather than cut short",
        on_note="read_file and get_url hand over the whole thing.",
        off_note=f"They stop at {config.FILE_MAX_DISPLAY_LENGTH} characters.")
    if chosen is not None:
        config.RETURN_ALL_FILE_CONTENT = chosen
    return _HANDLED


async def _cmd_record(chat, user_input: str, cmd: str):
    chosen = _switch(
        "/record", user_input[len("/record"):], config.SAVE_CHAT_HISTORY,
        "Chat history recording",
        f"conversations are saved under {config.SESSION_DIR}",
        on_note="This conversation is saved as you go; /sessions lists them.",
        off_note="Nothing more is written to disk for this conversation.")
    if chosen is not None:
        config.SAVE_CHAT_HISTORY = chosen
    return _HANDLED


def _choose_parts(question: str, confirm: str):
    """`picker.checklist` as `transfer` asks for it: labels in, rows out."""
    def choose(labels, descriptions):
        from aetheris import picker
        try:
            return picker.checklist(question, labels, descriptions, confirm=confirm)
        except RuntimeError as error:
            print(f"  {S.ERR}✗ The list could not be shown: {error}{S.R}\n")
            return None
    return choose


async def _cmd_backup(chat, user_input: str, cmd: str):
    """`/backup [file]`: the chosen parts of the home, into one zip."""
    from aetheris import transfer
    path = os.path.expanduser(user_input[len("/backup"):].strip())
    try:
        written = transfer.export(connect._ask, _choose_parts("Back up which parts?", "Back up"),
                                  path)
    except (OSError, ValueError) as error:
        print(f"  {S.ERR}✗ Could not back up: {error}{S.R}\n")
        return _HANDLED
    if written:
        print(f"  {S.OK}✓ Written to {written}{S.R} {S.GRAY}- /restore it on the other "
              f"machine.{S.R}\n")
    return _HANDLED


async def _cmd_restore(chat, user_input: str, cmd: str):
    """`/restore <file>`: the chosen parts of a /backup, into this home."""
    global _restored_providers
    import zipfile
    from aetheris import transfer
    path = os.path.expanduser(user_input[len("/restore"):].strip())
    if not path:
        print(f"  {S.ERR}✗ Usage: /restore <file>{S.R} {S.GRAY}- a zip /backup wrote.{S.R}\n")
        return _HANDLED
    try:
        done = transfer.import_(connect._ask, _choose_parts("Restore which parts?", "Restore"),
                                path)
    except (OSError, ValueError, zipfile.BadZipFile) as error:
        print(f"  {S.ERR}✗ Could not restore {path}: {error}{S.R}\n")
        return _HANDLED
    if done:
        _restored_providers = _restored_providers or "providers" in done
        labels = ", ".join(transfer.BY_KEY[key].label.lower() for key in done)
        print(f"  {S.OK}✓ Restored {labels}.{S.R} {S.GRAY}/restart to use the "
              f"restored settings, providers and MCP servers.{S.R}\n")
    return _HANDLED


async def _cmd_export(chat, user_input: str, cmd: str):
    # `user_input`, not `cmd`: see `_export_command`.
    _export_command(user_input[len("/export"):], chat.messages)
    return _HANDLED


async def _cmd_system(chat, user_input: str, cmd: str):
    # `user_input`, not `cmd`: see `_system_command`.
    _system_command(user_input[len("/system"):], chat.messages)
    return _HANDLED


async def _cmd_planmode(chat, user_input: str, cmd: str):
    elsewhere = providers.current().drives_turns
    chosen = _switch(
        "/planmode", user_input[len("/planmode"):], config.PLANMODE,
        "Plan mode",
        "the model must submit a plan for approval before it changes anything",
        on_note=("Your next message starts a plan-mode job on Attacca: its "
                 "agent investigates, shows the plan here and waits for you."
                 if elsewhere else
                 "It calls submit_plan_for_approval first and waits for you."),
        off_note="It goes straight at the work again.")
    if chosen is not None:
        config.PLANMODE = chosen
        if chosen and elsewhere:
            # Said again, it means "plan the next thing too".
            from aetheris import attacca
            attacca.plan_anew()
    return _HANDLED


async def _cmd_artifacts(chat, user_input: str, cmd: str):
    if not providers.current().drives_turns:
        print(f"  {S.GRAY}/artifacts lists what an Attacca agent made; this "
              f"session is on {providers.current().label}.{S.R}\n")
        return _HANDLED
    from aetheris import attacca
    attacca.show_artifacts(user_input[len("/artifacts"):])
    return _HANDLED


async def _cmd_skills(chat, user_input: str, cmd: str):
    arg = user_input.split(" ", 1)[1].strip().lower() if " " in user_input else ""
    if not arg:
        _listing(_show_skills, "Skills",
                 [(s["name"], f"[{s['source']}] {s['description'][:100]}",
                   (lambda s=s: tui._print_skill(s))) for s in skills.list_skills()])
    elif arg == "reload":
        skills.discover_skills(force=True)
        _refresh_system_prompt(chat.messages)
        print(f"  {S.OK}✓ Skills reloaded: {len(skills.list_skills())} available.{S.R}\n")
    elif arg.split()[0] in ("enable", "disable") and len(arg.split()) > 1:
        verb, name = arg.split(None, 1)
        item = claudesetup.find("skill", name.strip())
        if item is None:
            print(f"  {S.ERR}✗ No Claude Code skill named '{name.strip()}' - only those "
                  f"are switched here; your own are files to move or delete.{S.R}\n")
        else:
            problem = claudesetup.remember(item, verb == "enable")
            skills.discover_skills(force=True)
            _refresh_system_prompt(chat.messages)
            print(f"  {S.OK}✓ {item.name} {'on' if verb == 'enable' else 'off'}{S.R}\n")
            if problem:
                print(f"  {S.ERR}✗ {problem}{S.R}\n")
    else:
        print(f"  {S.ERR}✗ Usage: /skills [reload | enable <name> | disable <name>]{S.R}\n")
    return _HANDLED


async def _cmd_skill(chat, user_input: str, cmd: str):
    parts = user_input.split(" ", 1)
    if len(parts) < 2 or not parts[1].strip():
        print(f"  {S.ERR}✗ Usage: /skill <name>  (see /skills){S.R}\n")
        return _HANDLED
    skill = skills.get_skill(parts[1].strip())
    if skill is None:
        print(f"  {S.ERR}✗ Skill not found: {parts[1].strip()}{S.R}\n")
        return _HANDLED
    _fmt_tool_call("use_skill", {"skill_name": skill["name"]})
    result = skills.handle_use_skill(skill["name"])
    _fmt_tool_result("use_skill", result)
    print()             # one blank line, like every other command here
    chat.messages.append({"role": "user", "content": f"[Tool Result for 'use_skill']:\n{result}"})
    chat.session_id = save_session(chat.messages, chat.session_id)
    return _HANDLED


def _shown_call(item: dict) -> str:
    """A skipped call as the model wrote it: placeholders, not values."""
    shown = config.visible(tools.secret_call_shown(item["arguments"]).replace("\n", " ⏎ "))
    return shown if len(shown) <= 300 else f"{shown[:300]}… ({len(shown) - 300} more characters)"


async def _cmd_secrets(chat, user_input: str, cmd: str):
    """`/secrets`: what is hidden, the policy, and the calls waiting on a yes."""
    parts = user_input.split()
    sub = parts[1].lower() if len(parts) > 1 else ""
    number = int(parts[2]) if len(parts) > 2 and parts[2].isdigit() else 0
    if sub == "run":
        item = vault.forget_skipped(number) if number else None
        if not item:
            print(f"  {S.ERR}✗ Usage: /secrets run <n>{S.GRAY} - /secrets lists them{S.R}\n")
            return _HANDLED
        print(f"  {S.MUTED}◆ running {item['tool']}: {_shown_call(item)}{S.R}")
        vault.approve_once(item["tool"], item["arguments"])
        waiting = len(vault.skipped())
        try:
            result = tools.dispatch_tool(item["tool"], item["arguments"])
        finally:
            unused = vault.forget_approval(item["tool"], item["arguments"])
        result = vault.redact(result if isinstance(result, str) else str(result))
        print(f"\n{result}\n")
        if unused and result.startswith(config.TOOL_REFUSAL_PREFIX):
            # A rule, a guard or a hook refused it before it ran.
            if len(vault.skipped()) == waiting:
                vault.put_back(number, item)
            print(f"  {S.GRAY}It did not run, and is still in /secrets.{S.R}\n")
            return _HANDLED
        chat.messages.append({"role": "user", "content": (
            f"[System] Earlier, {item['tool']} was not run because it uses "
            f"{', '.join(item['names'])} and {item['why']}. The user has now run it "
            f"themselves (/secrets): {vault.redact(_shown_call(item))}\nResult:\n{result}")})
        return _HANDLED
    if sub == "allow":
        if len(parts) < 4:
            print(f"  {S.ERR}✗ Usage: /secrets allow <NAME> <host>{S.GRAY} - e.g. "
                  f"/secrets allow STRIPE_KEY api.stripe.com{S.R}\n")
            return _HANDLED
        if parts[2] not in vault.known():
            print(f"  {S.WARN}⚠ {parts[2]} is not in any .env here - kept anyway.{S.R}")
        for host in parts[3:]:
            ok, where = permissions.add_secret_host(parts[2], host)
            print(f"  {S.OK}✓ {parts[2]} may go to {host}{S.R} {S.MUTED}({where}){S.R}" if ok
                  else f"  {S.ERR}✗ {where}{S.R}")
        print()
        return _HANDLED
    if sub == "remove":
        if len(parts) < 3:
            print(f"  {S.ERR}✗ Usage: /secrets remove <NAME> [host]{S.R}\n")
            return _HANDLED
        ok, where = permissions.remove_secret_host(parts[2], parts[3] if len(parts) > 3 else "")
        print(f"  {S.OK}✓ {parts[2]}: {parts[3] if len(parts) > 3 else 'every host'} taken back{S.R}"
              f" {S.MUTED}({where}){S.R}\n" if ok else f"  {S.WARN}⚠ Nothing taken back: {where}{S.R}\n")
        return _HANDLED
    if sub == "rules":
        grants = permissions.secret_grants()
        print(f"\n  {S.BOLD}{S.ACCENT}Where a .env value may be sent{S.R}")
        for name, host, where in grants:
            print(f"  {S.WHITE}{name}{S.R} → {host}  {S.MUTED}{where}{S.R}")
        if not grants:
            print(f"  {S.GRAY}Nowhere yet: each use is asked about. Answer s or a there, or "
                  f"/secrets allow <NAME> <host>.{S.R}")
        for rule in config.SECRET_RULES or []:
            problem = tools.secret_rule_problem(rule)
            print(f"  {S.GRAY}SECRET_RULES{S.R} {config.visible(str(rule))}"
                  + (f"  {S.WARN}covers nothing: {problem}{S.R}" if problem else ""))
        print()
        return _HANDLED
    if sub in ("forget", "clear"):
        if len(parts) > 2 and not number:       # a typo is not "all of them"
            print(f"  {S.ERR}✗ Usage: /secrets forget [n]{S.R}\n")
        elif vault.forget_skipped(number) is None and number:
            print(f"  {S.ERR}✗ There is no {number} in /secrets.{S.R}\n")
        else:
            print(f"  {S.OK}✓ {'Dropped ' + str(number) if number else 'Cleared the list'}.{S.R}\n")
        return _HANDLED

    print(f"\n  {S.BOLD}{S.ACCENT}Secrets{S.R}")
    if not vault.enabled():
        print(f"  {S.WARN}SECRET_REDACT is off - nothing is hidden.{S.R}\n")
        return _HANDLED
    def short(path: str) -> str:
        home, here = os.path.expanduser("~"), os.getcwd()
        if path.startswith(here + os.sep):
            return os.path.relpath(path, here)
        return "~" + path[len(home):] if path.startswith(home + os.sep) else path

    shown = vault.files() + vault.files(env=False)
    print(f"  {S.GRAY}hidden from the model{S.R}  "
          + (", ".join(short(p) for p in shown) or f"{S.MUTED}no secret files found{S.R}"))
    print(f"  {S.GRAY}a command using one{S.R}    SECRET_USE {S.WHITE}{config.SECRET_USE}{S.R}"
          f"{S.MUTED}, {len(config.SECRET_RULES or [])} SECRET_RULES rule(s), asked "
          f"{config.SECRET_ASK_TIMEOUT}s{S.R}")
    waiting = vault.skipped()
    if not waiting:
        print(f"  {S.MUTED}No command is waiting.{S.R}\n")
        return _HANDLED
    print(f"\n  {S.INFO}Not run, waiting for you{S.R}")
    for index, item in enumerate(waiting, 1):
        print(f"  {S.ACCENT}{index:3}.{S.R} {S.WHITE}{item['tool']}{S.R} {_shown_call(item)}")
        print(f"       {S.MUTED}{', '.join(item['names'])} - {item['why']}{S.R}")
    print(f"  {S.GRAY}/secrets run <n> runs one · /secrets forget [n] drops one or all{S.R}\n")
    return _HANDLED


async def _cmd_mcp(chat, user_input: str, cmd: str):
    if mcp_client.startup_pending():
        _finish_mcp_startup(chat.messages)
    parts = user_input.split()
    sub = parts[1].lower() if len(parts) > 1 else ""
    args = parts[2:]
    injected = ""

    if not sub:
        _listing(_show_mcp, "MCP servers",
                 [(f"{s.name}  {s.state}{' · not signed in' if s.signed_out else ''}",
                   f"{len(s.tools)} tools · {s.error or s.target}"[:100],
                   (lambda s=s: _mcp_listing("all", s.name))) for s in mcp_client.all_servers()]
                 if config.MCP_ENABLED else [])
    elif sub in ("tools", "prompts", "all"):
        _mcp_listing(sub, args[0] if args else "")
    elif sub in ("reload", "refresh"):
        _settle_trust()
        sys.stdout.write(f"  {S.GRAY}⟳ reloading MCP servers… Ctrl+C skips{S.R}")
        sys.stdout.flush()
        mcp_client.reconnect()
        sys.stdout.write("\r\033[K")
        sys.stdout.flush()
        _refresh_system_prompt(chat.messages)
        print(f"  {S.OK}✓ MCP reloaded: {mcp_client.status_summary()}.{S.R}\n")
        _report_mcp_problems([s for s in mcp_client.all_servers() if s.state == "failed"])
    elif sub in ("connect", "reconnect"):
        if not args:
            print(f"  {S.ERR}✗ Usage: /mcp connect <server name>{S.R}\n")
        else:
            touched = mcp_client.reconnect(args[0])
            if not touched:
                print(f"  {S.ERR}✗ No MCP server named '{args[0]}'. See /mcp.{S.R}\n")
            else:
                server = touched[0]
                _refresh_system_prompt(chat.messages)
                if server.state == "connected":
                    print(f"  {S.OK}✓ '{server.name}' connected: {len(server.tools)} tool(s).{S.R}\n")
                else:
                    why = mcp_client.short_error(server.error) or (
                        f"/mcp enable {server.name} turns it on"
                        if server.state == "disabled" else "no reason was given")
                    print(f"  {S.ERR}✗ '{server.name}' is {server.state}:{S.R} "
                          f"{S.MUTED}{why}{S.R}\n")
    elif sub in ("login", "logout"):
        server = mcp_client.get_server(args[0]) if args else None
        url = str((server.spec or {}).get("url") or "") if server else ""
        names = mcp_client.user_config_names(server.spec) if server else []
        # Keys stay stored after their ${user_config.*} leaves the entry; logout still clears them.
        stored = bool(server) and bool(mcp_oauth.user_config(server.name, server.config_file))
        if not url and not names and not (sub == "logout" and stored):
            print(f"  {S.ERR}✗ Usage: /mcp {sub} <name of an http MCP server, "
                  f"or one with ${{user_config.NAME}} in it>{S.R}\n")
        elif sub == "logout":
            keys_gone = mcp_oauth.forget_user_config(server.name, server.config_file)
            gone = (bool(url) and mcp_oauth.forget(url)) or keys_gone
            print(f"  {S.OK}✓ Forgot the login for '{server.name}'.{S.R}\n" if gone
                  else f"  {S.MUTED}'{server.name}' had no stored login.{S.R}\n")
        elif names and not _ask_mcp_keys(server, names):
            pass                    # cancelled, and already said so
        else:
            oauth = not names
            try:
                if names:
                    server = mcp_client.reconnect(server.name)[0]
                    # Some servers want both: keys in the entry and an OAuth login for the 401.
                    oauth = bool(url) and server.error.startswith("needs a login")
                if oauth:
                    mcp_oauth.login(url, (server.spec or {}).get("oauth") or {},
                                    server.www_authenticate, say=_say_login,
                                    ask=lambda: connect._ask(
                                        f"  {S.INFO}address{S.R} {S.GRAY}(blank to cancel){S.R} {S.INFO}›{S.R} ",
                                        title=f"{server.name}: the address the login ended on"))
            except (mcp_oauth.OAuthError, OSError) as error:
                if str(error).startswith("cancelled"):
                    print(f"  {S.GRAY}Login cancelled.{S.R}\n")
                else:
                    print(f"  {S.ERR}✗ Login to '{server.name}' failed:{S.R} "
                          f"{S.MUTED}{mcp_client.short_error(error)}{S.R}\n")
            except KeyboardInterrupt:
                print(f"\n  {S.MUTED}Login cancelled.{S.R}\n")
            else:
                if oauth:
                    server = mcp_client.reconnect(server.name)[0]
                _refresh_system_prompt(chat.messages)
                if server.state == "connected":
                    print(f"  {S.OK}✓ Logged in; '{server.name}' connected: "
                          f"{len(server.tools)} tool(s).{S.R}\n")
                else:
                    print(f"  {S.WARN}⚠ Logged in, but '{server.name}' is {server.state}:{S.R} "
                          f"{S.MUTED}{mcp_client.short_error(server.error)}{S.R}\n")
    elif sub == "resources":
        print()
        print(mcp_client.list_resources_text(args[0] if args else ""))
        print()
    elif sub == "prompt":
        if len(args) < 2:
            print(f"  {S.ERR}✗ Usage: /mcp prompt <server> <prompt name> [key=value ...]{S.R}\n")
        else:
            server = mcp_client.get_server(args[0])
            if server is None or server.state != "connected":
                print(f"  {S.ERR}✗ No connected MCP server named '{args[0]}'.{S.R}\n")
            else:
                prompt_args = {}
                for token in args[2:]:
                    key, sep, value = token.partition("=")
                    if sep:
                        prompt_args[key] = value
                try:
                    fetched = server.get_prompt(args[1], prompt_args)
                except Exception as e:
                    print(f"  {S.ERR}✗ {server.name}: {e}{S.R}\n")
                else:
                    injected = mcp_client.prompt_to_text(fetched)
                    print(f"\n  {S.MUTED}─ prompt '{args[1]}' from {server.name}{S.R}")
                    print(_render_full(injected))
                    print()
    elif sub in ("on", "off"):
        config.MCP_ENABLED = sub == "on"
        if config.MCP_ENABLED:
            _report_mcp_problems(_connect_mcp_servers())
        else:
            mcp_client.shutdown()
        _refresh_system_prompt(chat.messages)
        _switch("/mcp", sub, config.MCP_ENABLED, "MCP",
                "the attached servers' tools are offered to the model",
                on_note=f"{mcp_client.status_summary()}. /mcp lists them.",
                off_note="No server's tools reach the model, and none is running.")
    elif sub in ("disable", "enable"):
        _mcp_switch_server(chat, sub == "enable", args)
    elif mcp_client.get_server(parts[1]) is not None:
        _mcp_listing("all", parts[1])   # one server, its whole story
    else:
        print(f"  {S.ERR}✗ Usage: /mcp [<name>|tools|prompts|all|resources|reload|connect <name>|disable <name>|enable <name>|login <name>|logout <name>|prompt <server> <name>|on|off]{S.R}\n")

    if not injected:
        return _HANDLED
    user_input = injected
    return _Next(user_input, cmd)


async def _cmd_perms(chat, user_input: str, cmd: str):
    parts = user_input.split(" ", 2)
    sub = parts[1].lower() if len(parts) > 1 else ""
    argument = parts[2].strip() if len(parts) > 2 else ""

    if not sub:
        _show_perms()
    elif sub in ("reload", "refresh"):
        _settle_trust()
        permissions.load_rules(force=True)
        allowed = len(permissions.rules_for("allow"))
        denied = len(permissions.rules_for("deny"))
        print(f"  {S.OK}✓ Permission rules reloaded: {allowed} allow, {denied} deny.{S.R}\n")
        for problem in permissions.errors:
            print(f"  {S.ERR}✗ {problem}{S.R}")
    elif sub in ("allow", "deny"):
        if not argument:
            print(f"  {S.ERR}✗ Usage: /perms {sub} <rule>   e.g. /perms {sub} run_cmd(git *){S.R}\n")
        else:
            saved, where = permissions.add_rule(argument, sub)
            if saved:
                print(f"  {S.OK}✓ {sub}: {argument}{S.R} {S.MUTED}({where}){S.R}")
                unknown = permissions.names_no_tool(argument)
                if unknown:
                    import difflib
                    from aetheris import toolspec
                    close = difflib.get_close_matches(unknown, [t.name for t in toolspec.TOOLS], n=1)
                    print(f"  {S.WARN}⚠ No tool is called '{unknown}', so this rule will never "
                          f"match.{S.R}{S.GRAY}"
                          f"{f' Did you mean {close[0]}?' if close else ''}{S.R}")
                print()
            else:
                print(f"  {S.ERR}✗ Could not save the rule: {where}{S.R}\n")
    else:
        print(f"  {S.ERR}✗ Usage: /perms [reload|allow <rule>|deny <rule>]{S.R}\n")
    return _HANDLED


def _show_hooks() -> None:
    """`/hooks`: every hook that will run, by event, and what could not be used."""
    loaded = hooks.load()
    print()
    print(f"  {S.BOLD}{S.ACCENT}Hooks{S.R}"
          f"{'' if config.HOOKS_ENABLED else f'  {S.WARN}(off: /set HOOKS_ENABLED on){S.R}'}")
    if not loaded:
        print(f"  {S.GRAY}None. Put them in {hooks.user_config_file()} or a "
              f"project's {hooks.PROJECT_CONFIG_FILE} - see docs/hooks.md.{S.R}")
    for event in hooks.EVENTS:
        chosen = [hook for hook in loaded if hook.event == event]
        if not chosen:
            continue
        print(f"  {S.WHITE}{event}{S.R}")
        for hook in chosen:
            match = ("" if event == "turn_end" or hook.match == "*" and hook.claude
                     else f"{S.ACCENT}{hook.match}{S.R}  ")
            print(f"    {match}{S.GRAY}{hook.command}{S.R}  {S.MUTED}({hook.source}){S.R}")
    for path in hooks.untrusted:
        print(f"  {S.WARN}⚠ {path} is not trusted, so none of its hooks run.{S.R}")
    for problem in hooks.errors:
        print(f"  {S.ERR}✗ {problem}{S.R}")
    print()


def _show_commands() -> None:
    """`/commands`: the person's own commands, where each comes from, and any problem."""
    found, problems = commands.discover(tui.reserved_names())
    print()
    print(f"  {S.BOLD}{S.ACCENT}Your commands{S.R}")
    if not found:
        print(f"  {S.GRAY}None yet. A prompt saved as {commands.directories()[1][1]}"
              f"{os.sep}<name>.md, or in a project's {commands.PROJECT_DIR}, is "
              f"/<name>; $ARGUMENTS in it is what you type after the name.{S.R}")
    width = max([len(name) for name in found] or [0]) + 1
    for name, entry in sorted(found.items()):
        about = entry["description"]
        if entry.get("skill") and len(about) > 80:      # a skill's is written for the model
            about = about[:79].rstrip() + "…"
        kind = ", skill" if entry.get("skill") else ""
        print(f"  {S.ACCENT}{'/' + name:<{width}}{S.R}  {S.GRAY}{about}{S.R}"
              f"  {S.MUTED}({entry['source']}{kind}){S.R}")
    for problem in problems:
        print(f"  {S.WARN}⚠ {problem}{S.R}")
    print()


async def _cmd_commands(chat, user_input: str, cmd: str):
    _show_commands()
    return _HANDLED


async def _cmd_hooks(chat, user_input: str, cmd: str):
    sub = user_input[len("/hooks"):].strip().lower()
    if sub in ("reload", "refresh"):
        _settle_trust()
        hooks.load(force=True)
        print(f"  {S.OK}✓ Hooks reloaded: {len(hooks.load())}.{S.R}")
        _show_hooks()
    elif not sub:
        _show_hooks()
    else:
        print(f"  {S.ERR}✗ Usage: /hooks [reload]{S.R}\n")
    return _HANDLED


async def _cmd_plugin(chat, user_input: str, cmd: str):
    _plugin_command(user_input.split(" ", 1)[1] if " " in user_input else "")   # /plugin or /plugins
    return _HANDLED


async def _cmd_think(chat, user_input: str, cmd: str):
    chosen = _switch(
        "/think", user_input[len("/think"):], config.SHOW_THINKING,
        "Model reasoning",
        "a reasoning model's scratch work is shown as it arrives",
        on_note="It is shown dimmed, and still never kept in the history.",
        off_note="It is hidden. It was never kept in the history either way.")
    if chosen is not None:
        config.SHOW_THINKING = chosen
    return _HANDLED


# HEAD when this harness started, for `/diff`: what the AI changed is the AI
# commits since. None until `main` has looked.
_session_start_head = None


def _print_patch(patch: str) -> None:
    """A patch drawn as an edit's diff is: numbered rows on red and green."""
    tools._show_patch(patch)


def _show_diff(argument: str) -> None:
    """`/diff`, `/diff <n>` and `/diff all`."""
    if not git_ops.repo_root():
        print(f"  {S.WARN}⚠ This directory is not a git repository, so the AI's "
              f"changes are not committed and there is nothing to show.{S.R}\n")
        return
    start = _session_start_head if _session_start_head is not None else git_ops.head()
    commits = git_ops.session_ai_commits(start)
    if not commits:
        note = "" if config.GIT_AUTO_COMMIT else " Auto-commit is off: /set GIT_AUTO_COMMIT on."
        print(f"  {S.GRAY}The AI has committed nothing in this session.{note}{S.R}\n")
        return
    if argument == "all":
        files = sorted({path for commit in commits for path, _, _ in commit["files"]})
        print(f"\n  {S.BOLD}{S.ACCENT}Net change to the {len(files)} file(s) the AI "
              f"changed this session{S.R} {S.MUTED}(as they are on disk now){S.R}\n")
        _print_patch(git_ops.net_patch(start, files) or "(no difference left)")
        print()
        return
    if argument:
        try:
            index = int(argument)
        except ValueError:
            index = 0
        if not 1 <= index <= len(commits):
            print(f"  {S.ERR}✗ Usage: /diff [all|1-{len(commits)}]{S.R}\n")
            return
        commit = commits[index - 1]
        print(f"\n  {S.BOLD}{S.ACCENT}{commit['sha']}{S.R} {S.WHITE}{commit['subject']}"
              f"{S.R} {S.MUTED}({commit['when']}){S.R}\n")
        _print_patch(git_ops.commit_patch(commit["sha"]) or "(nothing to show)")
        print()
        return
    print(f"\n  {S.BOLD}{S.ACCENT}What the AI changed this session{S.R} "
          f"{S.MUTED}({len(commits)} commit(s), oldest first){S.R}")
    for number, commit in enumerate(commits, 1):
        print(f"  {S.ACCENT}{number:3}.{S.R} {S.MUTED}{commit['sha']}{S.R} "
              f"{S.WHITE}{commit['subject']}{S.R} {S.GRAY}({commit['when']}){S.R}")
        for path, added, removed in commit["files"]:
            counts = (f"{S.OK}+{added}{S.R} {S.ERR}-{removed}{S.R}"
                      if added is not None and removed is not None else f"{S.GRAY}binary{S.R}")
            print(f"       {counts} {S.GRAY}{path}{S.R}")
    print(f"  {S.GRAY}/diff <n> shows one, /diff all the net change, /undo takes the "
          f"newest back.{S.R}\n")


async def _cmd_diff(chat, user_input: str, cmd: str):
    _show_diff(user_input[len("/diff"):].strip().lower())
    return _HANDLED


def _undo_from_checkpoint() -> bool:
    """Whether `/undo` takes back a checkpoint rather than an AI commit.

    In a repository a checkpoint is kept only for a write git did not commit.
    It is the newest change while HEAD is where it was taken, or when the top
    commit is not an AI one for git to take back.
    """
    if not (git_ops.enabled() and git_ops.repo_root()):
        return True
    taken_on = checkpoint.newest_head()
    if taken_on is None:
        return False
    return taken_on == git_ops.head() or not git_ops.last_ai_commit()[0]


async def _cmd_undo(chat, user_input: str, cmd: str):
    if _undo_from_checkpoint():
        ok, message = checkpoint.undo_last()
        if not ok and checkpoint.available() and not checkpoint.unfinished:
            # Refused because the file changed since: left in front, it would
            # be refused again on every /undo and hide every change below it.
            checkpoint.set_aside_newest()
            in_git = git_ops.enabled() and git_ops.repo_root()
            message += (f"\nIt is set aside: /undo again takes back the "
                        f"{'AI commit' if in_git else 'change'} before it.")
    else:
        ok, message = git_ops.undo_last()
    colour = S.OK if ok else S.WARN
    print(f"  {colour}{'✓' if ok else '⚠'} {message}{S.R}\n")
    return _HANDLED


async def _cmd_autocommit(chat, user_input: str, cmd: str):
    standing = []
    if not git_ops.repo_root():
        standing.append("This directory is not a git repository, so nothing "
                        "is committed either way - /undo still takes AI edits "
                        "back, from file snapshots.")
    recent = git_ops.recent_ai_commits(5)
    standing += [f"│ {c['sha']}  {c['subject']}  ({c['when']})" for c in recent]
    if recent:
        standing.append("╰─ /undo takes the newest one back")
    chosen = _switch(
        "/autocommit", user_input[len("/autocommit"):], config.GIT_AUTO_COMMIT,
        "Auto-commit",
        "each file an AI tool changes is committed on its own",
        on_note="Each AI edit gets its own commit; /undo takes one back.",
        off_note="AI edits are no longer committed for you.",
        extra=standing)
    if chosen is not None:
        config.GIT_AUTO_COMMIT = chosen
    return _HANDLED


async def _cmd_autoverify(chat, user_input: str, cmd: str):
    standing = [f"│ {name} in {os.path.basename(root) or root}: {reason}"
                for (name, root), reason in verify.turned_off().items()]
    standing.append("It runs only a check the project already declares - "
                    f"{', '.join(c.name for c in verify.CHECKS)} - and "
                    "never invents one.")
    chosen = _switch(
        "/autoverify", user_input[len("/autoverify"):], config.AUTO_VERIFY,
        "Auto-verify",
        "after a turn changes a file, this project's own check is run and "
        "a failure goes back to the model",
        on_note=("An edit that breaks the project's check comes back to the "
                 f"model with the error, up to {llm_client.MAX_VERIFY_FAILURES} times."),
        off_note="Nothing is run after an edit; checking the work is yours again.",
        extra=standing)
    if chosen is not None:
        config.AUTO_VERIFY = chosen
        # `on` after one turned itself off has to mean "try it again",
        # or the command would report ON and still run nothing.
        if chosen:
            verify.reset()
    return _HANDLED


async def _cmd_deepthink(chat, user_input: str, cmd: str):
    standing = [f"│ {i}. {stage.title}"
                for i, stage in enumerate(deepthink.STAGES, 1)]
    standing.append("├─ a request that needs no changes stops after the first.")
    standing.append("╰─ a final check that says it is not done starts again "
                    f"at 1, up to {config.DEEPTHINK_MAX_PASSES} times.")
    chosen = _switch(
        "/deepthink", user_input[len("/deepthink"):], config.DEEPTHINK,
        "Deepthink",
        f"one request becomes {len(deepthink.STAGES)} turns",
        on_note="Say what you want built and it will plan, argue with the "
                "plan, build it, review the diff, then run it.",
        off_note="Back to one turn per request.",
        extra=standing)
    if chosen is not None:
        config.DEEPTHINK = chosen
    return _HANDLED


async def _cmd_agents(chat, user_input: str, cmd: str):
    _agents_command(user_input[len("/agents"):])
    return _HANDLED


async def _cmd_remote(chat, user_input: str, cmd: str):
    _remote_command(user_input[len("/remote"):])
    return _HANDLED


async def _cmd_vm(chat, user_input: str, cmd: str):
    _vm_command(user_input[len("/vm"):])
    return _HANDLED


async def _cmd_set(chat, user_input: str, cmd: str):
    # The user's own casing, not `cmd`: a string setting keeps what
    # they typed, and only the name is case-insensitive.
    _set_command(user_input[len("/set"):], chat.messages)
    return _HANDLED


# Last of the commands on purpose: `/tdd <request>` arms the lock and
# then *falls through* with the request as the message, so it has to
# sit where falling through lands on the fall-through.
async def _cmd_tdd(chat, user_input: str, cmd: str):
    rest = user_input[len("/tdd"):].strip()
    if rest.lower() == "off":
        dropped = permissions.release(_TDD_LABEL)
        config.TDD_LOCK = False
        print(f"  {S.INFO}✓ /tdd lifted.{S.MUTED}"
              f"{f' {len(dropped)} rules dropped.' if dropped else ''}{S.R}\n")
        return _HANDLED
    if not rest:
        _arm_tdd()
        print(f"  {S.GRAY}Send your request now, or /tdd off to lift "
              f"it.{S.R}")
        print()
        return _HANDLED
    _arm_tdd()
    print()
    user_input = rest          # and on to the fall-through below
    return _Next(user_input, cmd)


# ---------------------------------------------------------------------------
# /init, /add-dir: what the project is
# ---------------------------------------------------------------------------

_INIT_TARGET = "AGENTS.md"
# Rebuild the system prompt once the turn `/init` started is over, so the file
# it wrote is what the rest of the session reads (`_take_refresh_after_turn`).
_refresh_after_turn = False


def _init_target(asked: str = "") -> tuple:
    """(file name, whether it already exists) for `/init` in this directory.

    The instructions file this directory already has - whichever of the names
    `systemprompt` reads comes first - so `/init` improves it rather than
    writing a second one beside it that would never be read. `AGENTS.md` when
    there is none, or the one named, if it is one of those names.
    """
    from aetheris.systemprompt import CONTEXT_FILES
    here = os.getcwd()
    if asked in CONTEXT_FILES:
        return asked, os.path.isfile(os.path.join(here, asked))
    for name in CONTEXT_FILES:
        if os.path.isfile(os.path.join(here, name)):
            return name, True
    return _INIT_TARGET, False


def _init_request(target: str, existing: bool, focus: str) -> str:
    """What `/init` sends: a request to study the project and write `target`."""
    lines = [
        f"[/init] Study this project and write `{target}`, the instructions file "
        f"at its root. Every future session here reads it before the first "
        f"message, so it should hold what a newcomer most needs and cannot see "
        f"at a glance.",
        "1. Look before you write. List the top directory, read the README, the "
        "build and package files (pyproject.toml, package.json, Cargo.toml, "
        "go.mod, Makefile, CI workflows) and enough of the source to see how it "
        "is organised. Never guess what you can read.",
        "2. Write only what is true and useful, in this order: what the project "
        "is, in a short paragraph; the exact commands to install, build, run, "
        "lint and test - one test on its own too, if there is a way; how the "
        "code is laid out and where the important parts live; the conventions a "
        "contributor must follow that one file does not show; and what surprises "
        "people.",
        "3. Keep it short - well under 200 lines. No generic advice, no list of "
        "every file, nothing you did not check.",
    ]
    if existing:
        lines.append(f"`{target}` already exists. Read it first and improve it: "
                     f"keep what is still right, correct what is stale, add what "
                     f"is missing. Edit it rather than writing it again from "
                     f"nothing.")
    if focus:
        lines.append(f"The user asks you to pay particular attention to: {focus}")
    lines.append("When it is written, say in two or three lines what it covers.")
    return "\n".join(lines)


def _take_refresh_after_turn() -> bool:
    global _refresh_after_turn
    wanted, _refresh_after_turn = _refresh_after_turn, False
    return wanted


async def _cmd_init(chat, user_input: str, cmd: str):
    global _refresh_after_turn
    from aetheris.systemprompt import CONTEXT_FILES
    focus = user_input[len("/init"):].strip()
    # `/init CLAUDE.md` names the file; anything else is what to look at.
    asked, focus = (focus, "") if focus in CONTEXT_FILES else ("", focus)
    target, existing = _init_target(asked)
    _refresh_after_turn = True
    print(f"  {S.MUTED}◆ /init - {'improving' if existing else 'writing'} "
          f"{S.GRAY}{target}{S.MUTED} from what is in this project{S.R}")
    request = _init_request(target, existing, focus)
    return _Next(request, request.lower())


def _show_added_dirs() -> None:
    print(f"\n  {S.BOLD}{S.ACCENT}Working directories{S.R}")
    print(f"  {S.ACCENT}•{S.R} {S.WHITE}{os.getcwd()}{S.R} {S.MUTED}(where it started){S.R}")
    for directory in config.ADDED_DIRS:
        print(f"  {S.ACCENT}•{S.R} {S.WHITE}{directory}{S.R} {S.MUTED}(/add-dir){S.R}")
    if not config.ADDED_DIRS:
        print(f"  {S.GRAY}  /add-dir <path> adds another, for this session.{S.R}")
    print()


async def _cmd_add_dir(chat, user_input: str, cmd: str):
    """`/add-dir <path>`: another directory counts as the project, for this session."""
    raw = user_input[len("/add-dir"):].strip().strip("\"'")
    if not raw:
        _show_added_dirs()
        return _HANDLED
    path = os.path.realpath(os.path.expanduser(raw))
    if not os.path.isdir(path):
        print(f"  {S.ERR}✗ Not a directory: {path}{S.R}\n")
        return _HANDLED
    if not tools._outside_workspace(path):
        print(f"  {S.GRAY}{path} is already part of the project.{S.R}\n")
        return _HANDLED
    config.ADDED_DIRS.append(path)
    # Told as well as allowed: a model that does not know the directory is
    # its to work in will not think to look there, or will ask first.
    chat.messages.append({"role": "user", "content": (
        f"[System] The user added {path} to this session's working directories. "
        f"Treat the files there as part of the project: read, search and edit "
        f"them by absolute path as you would the ones here. The working "
        f"directory is still {os.getcwd()}.")})
    print(f"  {S.OK}✓ Added:{S.R} {S.WHITE}{path}{S.R} {S.MUTED}- reads there are not "
          f"asked about, and accept-edits covers it, for this session.{S.R}\n")
    return _HANDLED


# ---------------------------------------------------------------------------
# /loop, /schedule, /tasks: work that runs later, or on its own
# ---------------------------------------------------------------------------

def _show_tasks() -> None:
    loops, jobs = scheduler.tasks(), background.jobs()
    print(f"\n  {S.BOLD}{S.ACCENT}Tasks{S.R}")
    if not loops and not jobs:
        print(f"  {S.GRAY}  None. /loop 5m <prompt>, /schedule in 20m <prompt>, or ask "
              f"the model to run a command in the background.{S.R}\n")
        return
    for task in loops:
        kind = (f"every {scheduler.every_text(task.every)}" if task.repeats
                else "once")
        runs = f", ran {task.runs}x" if task.runs else ""
        print(f"  {S.ACCENT}{task.id:>4}{S.R}  {S.WHITE}{task.prompt[:70]}{S.R}")
        print(f"        {S.MUTED}{kind}, next {scheduler.until(task)}{runs}{S.R}")
    for job in jobs:
        colour = S.INFO if job.running else (S.ERR if job.code else S.GRAY)
        print(f"  {S.ACCENT}{job.id:>4}{S.R}  {S.WHITE}$ {job.command[:68]}{S.R}")
        print(f"        {colour}{job.state()}{S.R}")
    print(f"  {S.GRAY}/tasks stop <id> ends one; /tasks stop all ends every one.{S.R}\n")


def _stop_tasks(which: str) -> None:
    which = which.strip().lower()
    if not which:
        print(f"  {S.ERR}✗ Usage: /tasks stop <id|all>{S.R}\n")
        return
    stopped = [task.id for task in scheduler.cancel(which)]
    if which == "all":
        stopped += [job.id for job in background.running() if background.stop(job.id)]
    elif which.startswith("b"):
        job = background.get(which)
        if job is not None and job.running:
            background.stop(which)
            stopped.append(which)
    if stopped:
        print(f"  {S.OK}✓ Stopped:{S.R} {S.WHITE}{', '.join(stopped)}{S.R}\n")
    else:
        print(f"  {S.GRAY}Nothing running under '{which}'. /tasks lists them.{S.R}\n")


def _schedulable(prompt: str) -> bool:
    first = prompt.split()[0].lower() if prompt.split() else ""
    if first in ("/loop", "/schedule", "/exit", "/quit", "/restart"):
        print(f"  {S.ERR}✗ {first} cannot be what a task sends.{S.R}\n")
        return False
    return True


async def _cmd_loop(chat, user_input: str, cmd: str):
    rest = user_input[len("/loop"):].strip()
    if not rest:
        _show_tasks()
        return _HANDLED
    if rest.split()[0].lower() in ("stop", "cancel"):
        _stop_tasks(rest.partition(" ")[2])
        return _HANDLED
    every, prompt = scheduler.split_interval(rest)
    if every <= 0 or not prompt.strip():
        print(f"  {S.ERR}✗ Usage: /loop <interval> <prompt>{S.GRAY} - e.g. /loop 5m "
              f"check the CI run and fix what fails{S.R}\n")
        return _HANDLED
    if not _schedulable(prompt):
        return _HANDLED
    task = scheduler.add_loop(every, prompt, first_now=True)
    clamped = (f" {S.MUTED}(the shortest is {scheduler.MIN_INTERVAL}s){S.R}"
               if every < scheduler.MIN_INTERVAL else "")
    print(f"  {S.OK}✓ Loop {task.id}:{S.R} {S.WHITE}{task.prompt}{S.R}")
    print(f"  {S.MUTED}Now, then every {scheduler.every_text(task.every)} the prompt is "
          f"free{clamped}{S.GRAY}. /tasks stop {task.id} ends it.{S.R}\n")
    return _HANDLED


async def _cmd_schedule(chat, user_input: str, cmd: str):
    rest = user_input[len("/schedule"):].strip()
    if not rest:
        _show_tasks()
        return _HANDLED
    if rest.split()[0].lower() in ("cancel", "stop"):
        _stop_tasks(rest.partition(" ")[2])
        return _HANDLED
    due, prompt = scheduler.split_when(rest)
    if due <= 0:
        print(f"  {S.ERR}✗ {prompt}.{S.GRAY} Usage: /schedule <when> <prompt>{S.R}\n")
        return _HANDLED
    if not prompt.strip():
        print(f"  {S.ERR}✗ What should be sent then?{S.GRAY} /schedule <when> <prompt>{S.R}\n")
        return _HANDLED
    if not _schedulable(prompt):
        return _HANDLED
    task = scheduler.add_once(due, prompt)
    at = time.strftime("%Y-%m-%d %H:%M", time.localtime(task.due))
    print(f"  {S.OK}✓ Scheduled {task.id}:{S.R} {S.WHITE}{task.prompt}{S.R}")
    print(f"  {S.GRAY}At {at} ({scheduler.until(task)}), once the prompt is free. "
          f"Only while this session is open. /tasks stop {task.id} drops it.{S.R}\n")
    return _HANDLED


async def _cmd_tasks(chat, user_input: str, cmd: str):
    rest = user_input[len("/tasks"):].strip()
    if rest.split() and rest.split()[0].lower() in ("stop", "cancel", "kill"):
        _stop_tasks(rest.partition(" ")[2])
    elif rest:
        print(f"  {S.ERR}✗ Usage: /tasks, or /tasks stop <id|all>{S.R}\n")
    else:
        _show_tasks()
    return _HANDLED


_COMMANDS = (
    (lambda cmd: cmd == "/usage", _cmd_usage),
    (lambda cmd: cmd == "/doctor", _cmd_doctor),
    (lambda cmd: cmd == "/help" or cmd.startswith("/help "), _cmd_help),
    (lambda cmd: cmd == "/clear", _cmd_clear),
    (lambda cmd: cmd == "/models", _cmd_models),
    (lambda cmd: cmd == "/model", _cmd_model),
    (lambda cmd: cmd == "/connect" or cmd.startswith("/connect "), _cmd_connect),
    (lambda cmd: cmd == "/sessions" or cmd.startswith("/sessions ") or cmd == "/load", _cmd_sessions),
    (lambda cmd: cmd == "/load" or cmd.startswith("/load "), _cmd_load),
    (lambda cmd: cmd == "/title" or cmd.startswith("/title "), _cmd_title),
    (lambda cmd: cmd == "/fork" or cmd.startswith("/fork "), _cmd_fork),
    (lambda cmd: cmd == "/update", _cmd_update),
    (lambda cmd: cmd == "/changelog", _cmd_changelog),
    (lambda cmd: cmd == "/restart", _cmd_restart),
    (lambda cmd: cmd == "/context" or cmd.startswith("/context "), _cmd_context),
    (lambda cmd: cmd == "/effort" or cmd.startswith("/effort "), _cmd_effort),
    (lambda cmd: cmd == "/copy" or cmd.startswith("/copy "), _cmd_copy),
    (lambda cmd: cmd == "/btw" or cmd.startswith("/btw "), _cmd_btw),
    (lambda cmd: cmd == "/rewind" or cmd.startswith("/rewind "), _cmd_rewind),
    (lambda cmd: cmd == "/compact" or cmd.startswith("/compact "), _cmd_compact),
    (lambda cmd: cmd == "/autotitle" or cmd.startswith("/autotitle "), _cmd_autotitle),
    (lambda cmd: cmd == "/automode" or cmd.startswith("/automode "), _cmd_automode),
    (lambda cmd: cmd == "/fullcontent" or cmd.startswith("/fullcontent "), _cmd_fullcontent),
    (lambda cmd: cmd == "/record" or cmd.startswith("/record "), _cmd_record),
    (lambda cmd: cmd == "/export" or cmd.startswith("/export "), _cmd_export),
    (lambda cmd: cmd == "/backup" or cmd.startswith("/backup "), _cmd_backup),
    (lambda cmd: cmd == "/restore" or cmd.startswith("/restore "), _cmd_restore),
    (lambda cmd: cmd == "/system" or cmd.startswith("/system "), _cmd_system),
    (lambda cmd: cmd == "/planmode" or cmd.startswith("/planmode "), _cmd_planmode),
    (lambda cmd: cmd == "/artifacts" or cmd.startswith("/artifacts "), _cmd_artifacts),
    (lambda cmd: cmd == "/skills" or cmd.startswith("/skills "), _cmd_skills),
    (lambda cmd: cmd == "/commands", _cmd_commands),
    (lambda cmd: cmd == "/skill" or cmd.startswith("/skill "), _cmd_skill),
    (lambda cmd: cmd == "/mcp" or cmd.startswith("/mcp "), _cmd_mcp),
    (lambda cmd: cmd == "/secrets" or cmd.startswith("/secrets "), _cmd_secrets),
    (lambda cmd: cmd == "/perms" or cmd.startswith("/perms "), _cmd_perms),
    (lambda cmd: cmd == "/hooks" or cmd.startswith("/hooks "), _cmd_hooks),
    (lambda cmd: cmd == "/plugin" or cmd.startswith("/plugin ")
     or cmd.split()[0] == "/plugins", _cmd_plugin),        # the alias, as `/quit` is
    (lambda cmd: cmd == "/think" or cmd.startswith("/think "), _cmd_think),
    (lambda cmd: cmd == "/undo", _cmd_undo),
    (lambda cmd: cmd == "/diff" or cmd.startswith("/diff "), _cmd_diff),
    (lambda cmd: cmd == "/autocommit" or cmd.startswith("/autocommit "), _cmd_autocommit),
    (lambda cmd: cmd == "/autoverify" or cmd.startswith("/autoverify "), _cmd_autoverify),
    (lambda cmd: cmd == "/deepthink" or cmd.startswith("/deepthink "), _cmd_deepthink),
    (lambda cmd: cmd == "/mode" or cmd.startswith("/mode "), _cmd_mode),
    (lambda cmd: cmd == "/agents" or cmd.startswith("/agents "), _cmd_agents),
    (lambda cmd: cmd == "/remote" or cmd.startswith("/remote "), _cmd_remote),
    (lambda cmd: cmd == "/vm" or cmd.startswith("/vm "), _cmd_vm),
    (lambda cmd: cmd == "/set" or cmd.startswith("/set "), _cmd_set),
    (lambda cmd: cmd == "/tdd" or cmd.startswith("/tdd "), _cmd_tdd),
    (lambda cmd: cmd == "/init" or cmd.startswith("/init "), _cmd_init),
    (lambda cmd: cmd == "/add-dir" or cmd.startswith("/add-dir "), _cmd_add_dir),
    (lambda cmd: cmd == "/loop" or cmd.startswith("/loop "), _cmd_loop),
    (lambda cmd: cmd == "/schedule" or cmd.startswith("/schedule "), _cmd_schedule),
    (lambda cmd: cmd == "/tasks" or cmd.startswith("/tasks "), _cmd_tasks),
)


def _shell_prefix() -> str:
    """What starts a line the person runs as a shell command: `/set SHELL_PREFIX`.

    The prompt coloured a line by the setting while this loop ran only `!`, so
    `/set SHELL_PREFIX $` coloured `$ ls` as a command and sent it to the model.
    """
    return str(config.SHELL_PREFIX or "!")


def _unknown_command(line: str) -> bool:
    """Say so, and True, when `line` is a slash command that nothing took.

    `/hlep`, or `/model gpt-4o` for a command that takes no argument, used to
    go to the model as a message and cost a turn. A line that only looks like
    one - `/tmp 정리해줘`, a directory that exists - still goes through.
    """
    # A space or the end only: `expand` takes a custom command's arguments
    # after a space, so `/rev` and a pasted newline is still a message. ASCII
    # only, so "/help가 뭐야" - a sentence about /help - is a message too.
    match = re.match(r"/([A-Za-z][A-Za-z0-9_-]*)(?: |$)", line)
    if not match or os.path.exists("/" + match.group(1)):
        return False
    name = match.group(1).lower()
    known = tui.reserved_names()
    # A folder here named like a command does not make `/model gpt-4o` a path.
    if name not in known and os.path.exists(match.group(1)):
        return False
    if name in known:
        print(f"  {S.ERR}✗ /{name} takes no arguments.{S.R} {S.GRAY}Type /{name} "
              f"on its own.{S.R}\n")
        return True
    import difflib
    close = ([{"resume": "sessions"}[name]] if name == "resume" else
             difflib.get_close_matches(name, sorted(known), n=1, cutoff=0.6))
    hint = f" Did you mean /{close[0]}?" if close else ""
    print(f"  {S.ERR}✗ Unknown command /{name}{S.R}{S.GRAY} - not sent to the model."
          f"{hint or ' /help lists the commands.'} To send it anyway, start it with //.{S.R}\n")
    return True


async def _slash_command(chat, user_input: str, cmd: str):
    """Run the command `cmd` names. `_HANDLED`, `_LEAVE`, or a `_Next`.

    Every matcher is the whole word or the word and a space. Four of them used
    to be a bare prefix, so a message that only began like one was taken for
    it: "/systemd keeps restarting nginx" set the persona to "d keeps
    restarting nginx", and "/exporter" wrote a file called "er".
    """
    for wanted, handler in _COMMANDS:
        if wanted(cmd):
            outcome = await handler(chat, user_input, cmd)
            if not isinstance(outcome, _Next):
                return outcome
            user_input, cmd = outcome
    return _Next(user_input, cmd)



def _in_daemon(work, *arguments) -> concurrent.futures.Future:
    """`work(*arguments)` on a daemon thread. Not an executor: Python joins an
    executor's threads at exit, even after `shutdown(wait=False)`, so an error or
    a Ctrl+C during start-up waited for the hooks, up to their timeout."""
    future = concurrent.futures.Future()

    def run() -> None:
        try:
            future.set_result(work(*arguments))
        except BaseException as error:      # raised where the result is asked for
            future.set_exception(error)
    threading.Thread(target=run, daemon=True).start()
    return future


# What start-up left running behind the first prompt: (what is run, its future)s
# and what the banner said is wrong with the provider. None once
# `_finish_startup` has taken it all in. The `_Chat` is asked for its messages
# each time: `/clear` puts another list there.
_starting = None
_start_skipped = False          # Ctrl+C: what is left of it is not waited for again
_started_chat = None


def _start_behind(chat, source: str) -> None:
    """Start what takes a while, for the prompt to open without it: the
    SessionStart hooks, and asking the provider what its model can do."""
    global _starting, _started_chat, _start_skipped

    def ask() -> str:
        systemprompt.native_tools_active()      # kept for the prompt's next build
        return providers.current().ready()

    known = providers.current().ready(ask=False)
    _starting = ({"SessionStart hooks": _in_daemon(hooks.session_start, source),
                  "the model provider": _in_daemon(ask)}, known)
    _started_chat, _start_skipped = chat, False


def _provider_asked() -> bool:
    """Whether the system prompt can be built without waiting for the provider."""
    asking = _starting and _starting[0].get("the model provider")
    return not asking or asking.done()


def _finish_startup(wait: bool = True) -> None:
    """Take in what start-up left running, waiting for what still is.

    Called before the first line is acted on, which needs the hooks' context
    and the model's tool protocol, and by `_watch_startup`, which waits for
    nothing. What Ctrl+C skips is left for that one.
    """
    global _starting, _start_skipped
    if _starting is None:
        return
    work, known = _starting
    out = sys.__stdout__ or sys.stdout
    if wait and not _start_skipped and not all(future.done() for future in work.values()):
        out.write(f"  {S.GRAY}⟳ finishing start-up… Ctrl+C skips{S.R}")
        out.flush()
        restore = mcp_client._hear_ctrl_c()
        try:
            # Short sleeps: on Windows Ctrl+C does not end a wait on a future.
            while not all(future.done() for future in work.values()):
                time.sleep(0.05)
        except KeyboardInterrupt:
            _start_skipped = True
        finally:
            restore()
            out.write("\r\033[K")
            out.flush()
    over = {name: future for name, future in work.items() if future.done()}
    left = {name: future for name, future in work.items() if name not in over}
    _starting = (left, known) if left else None
    if not over:
        return
    for name, future in over.items():
        try:
            said = future.result()
        except Exception as error:
            print(f"  {S.WARN}⚠ {name}: {error}{S.R}")
            continue
        if isinstance(said, hooks.Outcome):
            hooks.say(said)
        elif said and said != known:
            print(f"  {S.WARN}⚠ {said}{S.R}")
    if hooks.session_section() or (
            _provider_asked() and systemprompt.native_tools_active() != systemprompt.prompt_is_native):
        _refresh_system_prompt(_started_chat.messages)
        _report_usage(_started_chat.messages)


async def _watch_startup() -> None:
    """While the prompt is open, say how each part of start-up went once it is
    over: a slow hook keeps neither a failed server nor a missing model quiet."""
    while _starting is not None or mcp_client.startup_pending():
        await asyncio.sleep(0.1)
        if not _provider_asked():
            continue            # the system prompt would be built waiting for it
        try:
            if _starting is not None and any(future.done() for future in _starting[0].values()):
                _finish_startup(wait=False)
            if mcp_client.startup_pending() and not mcp_client.startup_running():
                _finish_mcp_startup(_started_chat.messages)
        except Exception:
            return              # never let the watcher be the reason a prompt dies


def _dial_attacca() -> None:
    """Connect to Attacca once the MCP servers are up, so the first
    announcement already lists theirs."""
    from aetheris import attacca
    while mcp_client.startup_running():
        time.sleep(0.05)
    attacca.connect_in_background()


async def main(resume_id: str = "") -> None:

    if config.CURRENT_OS == "Windows":
        os.system("")

    if tui.light_background():
        config.use_light_background()
    screen.install()
    sidebar.start()
    sidebar.hold()
    print("\033[2J\033[H", end="")
    global _session_start_head
    if _session_start_head is None:         # else it came with `/restart`
        _session_start_head = git_ops.head()
    paths.close_home()
    sandbox.release()           # labels a crashed Windows run left low
    providers.apply_startup()
    _settle_trust()
    # The prompt comes first. Whatever is connected to or waited for goes on
    # behind it: the MCP servers here, the rest in `_start_behind`.
    mcp_client.connect_all_in_background()
    if providers.current().drives_turns and providers.current().api_key:
        _in_daemon(_dial_attacca)
    providers.ask_daemon = False
    sidebar.release()

    current_session_id = None
    # Adopted before the banner, so the banner reports the resumed session's
    # model rather than the one it is about to be replaced by; replayed after
    # it, so the transcript reads downwards from the header as it did the first
    # time. `cli()` has already established that the id names a real file.
    resumed = load_session(resume_id) if resume_id else None
    if resumed:
        messages = _adopt_session(resumed)
        current_session_id = resume_id
        hooks.current_session = resume_id      # so SessionStart already has its transcript

    if not resumed:
        messages = [{"role": "system", "content": _compose_system_prompt()}]
    _welcome()
    update.start_check()
    _report_mcp_problems([])            # the config files'; a server's come later
    _report_strays()
    _report_keyring()
    agent_id = channel.join(_agent_label())
    _report_agents(agent_id)
    if agent_id:
        # The prompt above was built before this session had an id. Rebuilt
        # here, once, while nothing has been sent yet, so the model knows which
        # agent it is before its first turn rather than having to infer it from
        # a message addressed to a name it has never been given.
        _refresh_system_prompt(messages)
    _open_saved_remote()
    _report_usage(messages)

    if resume_id:
        if resumed:
            print(f"  {S.OK}✓ Resumed session: {config.SESSION_TITLE or resume_id} "
                  f"(Model: {config.MODEL}){S.R}\n")
            _draw_loaded(messages)
        else:
            print(f"  {S.ERR}✗ Session not found: {resume_id}{S.R}")
            print(f"  {S.GRAY}Starting a new one instead.{S.R}\n")

    providers.ask_daemon = True
    if config.PROMPT_TOOLKIT_AVAILABLE:
        paths.ensure_home()          # FileHistory opens its file straight away
        session_pt = _prompt_session()

    # Which MCP servers the system prompt was built for, so a load can be
    # noticed. Sorted, so the comparison is about the set and not the order.
    mcp_servers_in_prompt = sorted(config.LOADED_MCP_SERVERS)

    global _stoppable, _deferred_interrupt
    give_back_ctrl_c = _own_ctrl_c()
    chat = _Chat(messages, current_session_id, mcp_servers_in_prompt)
    # After `_adopt_session`, which sets the session id the hooks are told.
    _start_behind(chat, "resume" if resumed else "startup")
    statusline.info = lambda: _status_info(chat)
    sidebar.info = statusline.info
    typebox.bottom = lambda: f"{_toolbar()}  {S.GRAY}· esc to interrupt{S.R}"

    while True:
        if _deferred_interrupt:
            _deferred_interrupt = False
            _say_how_to_leave()
        update.announce()
        _stoppable = True
        try:
            user_input = await _read_line(
                session_pt if config.PROMPT_TOOLKIT_AVAILABLE else None)
            # A console that hands back surrogate escapes would otherwise poison
            # the history: every later save and request would raise.
            if not any(user_input is other
                       for other in (IDLE_CALL, RESIZED, WEB_TURN, EXPANDED)):
                user_input = config.safe_text(user_input)
        except (KeyboardInterrupt, asyncio.CancelledError) as pressed:
            leaving = _interrupted(pressed)
            stopped = True
            await _absorb_cancel()
            if not leaving:
                _say_how_to_leave()
                continue
            print()
            _leave(current_session_id)
            break
        except EOFError:
            # Ctrl+D is not pressed by accident the way Ctrl+C is.
            print()
            _leave(current_session_id)
            break
        finally:
            _stoppable = False

        if user_input is EXPANDED:
            _toggle_transcript()
            continue
        _leave_expanded(user_input)

        if user_input and user_input is not RESIZED \
                and user_input not in ("/exit", "/quit"):
            _finish_startup()

        if user_input is IDLE_CALL:
            # Outside the `try` above on purpose: Ctrl+C at an approval prompt
            # for a call nobody here made means "not that", not "quit".
            pressed_at, _stoppable = _last_interrupt, True
            try:
                _serve_idle_calls()
            finally:
                _stoppable = False
            if await _settle_caught(pressed_at):
                _leave(current_session_id)
                break
            continue

        if user_input is WEB_TURN:
            leaving = False
            _stoppable = True
            try:
                current_session_id = await _follow_web_turn(messages, current_session_id)
            except (KeyboardInterrupt, asyncio.CancelledError) as pressed:
                leaving = _interrupted(pressed)
                await _absorb_cancel()
                # What had been said by then is in `messages` already.
                config.repair_messages(messages)
                current_session_id = save_session(messages, current_session_id)
                if not leaving:
                    print(f"\n  {S.WARN}⏹ Stopped following{S.GRAY} - the turn goes "
                          f"on in Attacca.{S.R}")
                    _say_how_to_leave()
            finally:
                _stoppable = False
            if leaving:
                _leave(current_session_id)
                break
            continue

        if user_input is RESIZED:
            _draw_again(messages)
            continue

        if not user_input:
            continue

        if user_input.startswith(_shell_prefix()):
            # The user's own command, not the model's. It still goes into the
            # conversation, because the reason to run `!git status` mid-chat is
            # almost always so that the next question can be about its output.
            command = user_input[len(_shell_prefix()):].strip()
            if not command:
                print(f"  {S.ERR}✗ Usage: !<shell command>{S.R}\n")
                continue
            print(f"\n  {S.MUTED}${S.R} {S.WHITE}{command}{S.R}")
            # Ctrl+C here stops the command - `safe_run_cmd` catches it - and
            # the prompt that follows says how to leave.
            pressed_at, _stoppable = _last_interrupt, True
            try:
                output = _run_user_command(command)
            finally:
                _stoppable = False
            ref = transcript.shell(command, output)
            with transcript.paused():
                _fmt_tool_result(command, output, max_lines=tui.SHELL_LINES, ref=ref)
            print()
            if await _settle_caught(pressed_at):
                _leave(current_session_id)
                break
            if not config.RETURN_SHELL_OUTPUT:
                # Theirs alone: run, shown, and in no copy a model reads.
                continue
            # On screen it is theirs and unredacted - they ran it. What goes
            # into the conversation is not: that reaches the provider and the
            # session file, and `!cat .env` should not be how a key gets there.
            # `safe_run_cmd` is called directly here, so `dispatch_tool`'s own
            # redaction is not in the way.
            kept = f"[Shell] $ {command}\n{output}"
            hidden = vault.redact(kept)
            if hidden != kept:
                # Said rather than left to be discovered. The screen has the
                # real output and the model's copy does not, and the only way
                # to find that out used to be noticing `{{env:…}}` in a
                # directory listing and wondering what was wrong. A `.env`
                # value that is also an ordinary word - a project directory, a
                # user name - matches everywhere it appears, which is the
                # price of never letting one through.
                names = ", ".join(vault.used_in({"v": hidden}))
                if names:
                    print(f"  {S.GRAY}◆ {names} from .env {'is' if names.count(',') == 0 else 'are'} "
                          f"hidden in the copy the model gets. {S.ACCENT}/set SECRET_REDACT off"
                          f"{S.GRAY} stops that.{S.R}\n")
                if vault.hide_own(kept) != kept:
                    print(f"  {S.MUTED}◆ an API key this harness uses is hidden in the "
                          f"copy the model gets.{S.R}\n")
            messages.append({"role": "user", "content": hidden})
            current_session_id = save_session(messages, current_session_id)
            continue

        cmd = user_input.lower()
        if _refused_from_remote(cmd):
            continue
        if cmd in ("/exit", "/quit"):
            _leave(current_session_id)
            break
        # The slash commands, one handler each: see `_COMMANDS`.
        chat.messages, chat.session_id = messages, current_session_id
        chat.mcp_servers = mcp_servers_in_prompt
        typed = user_input
        before = (chat.messages, len(chat.messages))
        try:
            with _kept_output(cmd) as printed, _paged_output(cmd):
                outcome = await _slash_command(chat, user_input, cmd)
        except Exception as error:
            # A mistake in one command is that command's failure, not the
            # session's: this used to fall through to `cli` and end the program.
            print()
            connect._print_problem(f"{cmd} failed", error)
            continue
        messages, current_session_id = chat.messages, chat.session_id
        mcp_servers_in_prompt = chat.mcp_servers
        if outcome is _LEAVE:
            break
        if outcome is _HANDLED:
            if printed and messages is before[0] and len(messages) == before[1]:
                # Same conversation, nothing added to it: the output is the
                # only record of what was asked, so it is kept for a redraw.
                transcript.aside(len(messages), typed, _masked("".join(printed)))
                if current_session_id:
                    current_session_id = save_session(messages, current_session_id)
            continue
        user_input, cmd = outcome

        # Not a built-in, so perhaps one of the person's own: a saved prompt
        # under a name, sent as though it had been typed out.
        expanded, custom = commands.expand(user_input, tui.reserved_names())
        if custom is not None:
            print(f"  {S.MUTED}◆ /{custom['name']} {S.GRAY}{custom['path']}{S.R}")
            user_input = expanded
            if custom.get("skill") and custom["skill"] not in config.LOADED_SKILLS:
                config.LOADED_SKILLS.append(custom["skill"])
        elif user_input == typed and _unknown_command(user_input):
            continue

        # Every slash command has had its turn and continued; what is left is a
        # message for the model, so this is where an `@path` becomes context.
        # Before the plan-mode note, so the attachment stays under the sentence
        # the user wrote rather than under a system aside.
        user_input, attached_images = _attach_mentions(user_input)

        if config.PLANMODE and not config.DEEPTHINK and not _attacca_plans():
            if config.AUTO_ALLOW:
                plan_prompt = (
                    "\n\n[System Note: PLAN MODE is ON. For complex tasks or file modifications, you MUST use the `submit_plan_for_approval` tool before executing changes. Since AUTOMODE is ON, it will auto-approve. Follow your blueprint and verify afterwards.]"
                )
            else:
                plan_prompt = (
                    "\n\n[System Note: PLAN MODE is ON. For complex tasks, system changes, or file modifications:\n"
                    "1. Explore the codebase using search/read tools.\n"
                    "2. You MUST call the `submit_plan_for_approval` tool to present your blueprint and wait for the tool's result.\n"
                    "3. DO NOT use edit/write/run_cmd tools until the plan is approved via the tool's return value.\n"
                    "For simple conversational queries, you may answer directly.]"
                )
            user_input += plan_prompt

        if config.TDD_LOCK:
            # Told as well as enforced. The refusal alone would work, but it
            # costs a tool call to discover, and a model that knows the test is
            # off limits spends that call on the code instead. The last
            # sentence is the escape hatch: sometimes the test really is wrong,
            # and saying so is a better answer than six tries at satisfying it.
            user_input += (
                "\n\n[System Note: TDD MODE is ON for this request. This "
                "project's test files are locked - edit_file, write_file, "
                "delete_file, copy_file and move_file are refused on them, and trying "
                "will not work. Make the failing test pass by changing the "
                "code it tests. If you conclude the test itself is wrong, say "
                "so and stop; do not work around it.]")

        # Claude Code's UserPromptSubmit: a hook may drop the prompt or add to it.
        submitted = hooks.run_event("UserPromptSubmit", {"prompt": user_input})
        hooks.say(submitted)
        if submitted.block or submitted.stop:
            print(f"  {S.WARN}✗ prompt dropped by a hook: {submitted.reason}{S.R}\n")
            continue
        if submitted.context:
            user_input += f"\n\n[Hook context]\n{submitted.context}"
        hooks.take_halt()

        _finish_mcp_startup(messages)
        _match_prompt_to_model(messages)
        # Loading an MCP server changes what belongs in the system prompt: the
        # index should stop announcing a server whose tools are now listed, and
        # over the text protocol the prompt is where those tools live. The
        # prompt is not rebuilt every turn - a stable prefix is what the hosted
        # providers cache - so it is rebuilt exactly when that set has moved.
        if sorted(config.LOADED_MCP_SERVERS) != mcp_servers_in_prompt:
            _refresh_system_prompt(messages)
            mcp_servers_in_prompt = sorted(config.LOADED_MCP_SERVERS)

        # What the other agents said reaches the model here, ahead of the user's
        # own message so that the request stays the last thing in the history.
        # The person has already seen these at the prompt - the two cursors are
        # separate - so this only says that they were passed on.
        channel.heartbeat(_agent_label())
        arrived = channel.turn_note()
        if arrived:
            messages.append({"role": "user", "content": arrived})
            print(f"  {S.MUTED}↪ passed the channel messages to the model{S.R}")
        # What a language server found after the last reply ended - a cold
        # start's first check - before the model reads the line, unwaited.
        from aetheris import lsp
        found, summary = lsp.late(0)
        if found:
            messages.append({"role": "user", "content": found})
            print(f"  {S.MUTED}↪ {summary}; passed them to the model{S.R}")
        # Background commands that ended while nobody was asking: the model
        # started them, so it hears how they went before it reads the line.
        ended = background.take_finished()
        if ended:
            messages.append({"role": "user", "content": background.note(ended)})
            print(f"  {S.MUTED}↪ background job {', '.join(j.id for j in ended)} "
                  f"ended; passed it to the model{S.R}")
        # From here the turn is judged on whether it does anything. `_read_line`
        # reads the verdict before opening the next prompt, and it decides both
        # whether the channel may press Enter again and - through
        # `channel.talk_streak` - whether another message may be sent at all.
        channel.reset_work()
        # The anchor every channel note ends on, taken only from a line a person
        # typed. A turn the channel started by itself carries a peer's question,
        # and letting that become "the job" is precisely the drift the anchor
        # exists to stop - the boat would be steering itself up the mountain.
        if not _auto_woke:
            channel.set_job(user_input)

        # One turn starts here and covers everything done to answer it - the
        # tool loop's follow-up requests, deepthink's six stages, any sub-agent -
        # so `/usage` reports what the question cost rather than what its last
        # request cost.
        config.next_turn()
        transcript.start(_as_typed(user_input))
        # The remote's own badge: a phone that cannot tell "thinking" from
        # "finished and silent" is a phone you have to keep refreshing.
        remote.set_busy(True)
        # Nothing should be waiting to be looked at when a turn begins. A
        # `view_image` whose turn died before its result was appended would
        # otherwise hang its picture on a later, unrelated message.
        images.forget_pending()
        # What `/rewind` goes back to: everything up to here, the channel's
        # notes included, and not this prompt.
        rewind.mark(messages, user_input)
        turn = {"role": "user", "content": user_input}
        if attached_images:
            # Beside `content`, never inside it: invariant 5.3 wants the stored
            # history to stay plain text, and these are paths rather than bytes
            # so a saved session does not carry a screenshot around forever.
            turn["images"] = attached_images
        messages.append(turn)
        config.repair_messages(messages)
        current_session_id = save_session(messages, current_session_id)

        driven_elsewhere = providers.current().drives_turns
        leaving = False
        stopped = False
        outcome_of_turn = "done"
        started = time.monotonic()
        tui.escaped = False
        _stoppable = True
        try:
            typebox.open_box()
            if driven_elsewhere:
                # Attacca runs the loop - and its own context - on its side;
                # this end runs the tools it asks for. Nothing here to compact,
                # and no six local stages for deepthink to run.
                if config.DEEPTHINK:
                    print(f"  {S.MUTED}◆ /deepthink is for a model this harness "
                          f"drives; Attacca runs its own loop.{S.R}")
                from aetheris import attacca
                await attacca.run_turn(messages)
            elif config.DEEPTHINK:
                # deepthink drives its own turns, and manages context between
                # them - it is several passes over one request, not one.
                await deepthink.run(messages)
            else:
                await manage_context(messages)
                await chat_turn(messages)
                await _stop_hooks(messages)

            current_session_id = save_session(messages, current_session_id)

            # Name the session once, from the exchange that just finished. With
            # Attacca the name is Attacca's own - it titles every session, and
            # there is no model here to ask for another.
            if driven_elsewhere:
                current_session_id = await _name_from_attacca(current_session_id)
            elif config.AUTO_TITLE and not config.SESSION_TITLE and current_session_id:
                sys.stdout.write(f"  {S.MUTED}✎ naming session…{S.R}")
                sys.stdout.flush()
                title = await generate_session_title(messages)
                sys.stdout.write("\r\033[K")
                sys.stdout.flush()
                if title:
                    current_session_id = rename_session(current_session_id, title)
                    print(f"  {S.MUTED}✎ session titled: {S.GRAY}{config.SESSION_TITLE}{S.R}\n")

        except (KeyboardInterrupt, asyncio.CancelledError) as pressed:
            # Ctrl+C in the middle of a turn stops the turn, not the program.
            # What was already said and done stays in the conversation; the
            # reply that was cut off was never appended, so the next message
            # follows the question it would have answered.
            leaving = _interrupted(pressed)
            outcome_of_turn = "stopped"
            await _absorb_cancel()
            current_session_id = save_session(messages, current_session_id)
            _say_stopped(leaving)
        except Exception as e:
            # Wrapped rather than run off the edge: this catches a provider
            # refusing the request, and that message names the key, the quota
            # or the model id that has to change.
            outcome_of_turn = "error"
            print()
            connect._print_problem("Error", e)
        finally:
            _stoppable = False
            typebox.close_box()
            remote.set_busy(False)
            _report_usage(messages)
            _run_turn_end_hooks(outcome_of_turn)
            if _take_refresh_after_turn():
                # `/init` has just written the instructions file the system
                # prompt is built from; read it in now rather than next session.
                _refresh_system_prompt(messages)
                mcp_servers_in_prompt = sorted(config.LOADED_MCP_SERVERS)
            # Not after Ctrl+C: whoever pressed it is already looking.
            if not stopped:
                _ring_if_long(time.monotonic() - started)
            # `/tdd` is armed for one request and lifts itself here - including
            # when the turn ended in an error or the user interrupted it. A
            # lock that outlives what it was asked for is a lock nobody
            # remembers turning on.
            if config.TDD_LOCK:
                permissions.release(_TDD_LABEL)
                config.TDD_LOCK = False
                print(f"  {S.MUTED}◆ /tdd lifted - the test files are writable "
                      f"again.{S.R}\n")
        if leaving:
            _leave(current_session_id)
            break

    give_back_ctrl_c()


def _use_utf8_output() -> None:
    """Make sure the harness can print its own interface.

    The TUI is drawn with box characters - the tool call alone uses U+25B8 and
    U+2570 - and an answer is routinely not ASCII either. A Windows console
    handles those, but a *pipe* on Windows does not: Python falls back to the
    locale code page there, cp1252 or cp949, and the first tool call raises
    UnicodeEncodeError halfway through drawing itself. Redirecting the output
    to a file should not crash the program.

    `errors="replace"` rather than "strict" for the same reason: a character
    the terminal genuinely cannot show is worth one replacement glyph, never a
    traceback in the middle of an answer.
    """
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass          # not a real stream, or an encoding it will not take


def _rule_list(given: list) -> list:
    """Rules as typed after a flag: one per argument, or several split by commas
    outside brackets - `"Bash(git log *),Read"` - as Claude Code takes them."""
    rules = []
    for chunk in given:
        depth, start = 0, 0
        for at, char in enumerate(chunk + ","):
            depth += {"(": 1, ")": -1}.get(char, 0)
            if char == "," and depth <= 0:
                if chunk[start:at].strip():
                    rules.append(chunk[start:at].strip())
                start = at + 1
    return rules


def _apply_run_flags(args: argparse.Namespace) -> None:
    """The flags that hold for this run only: nothing of them is saved."""
    global APPENDED_PROMPT
    if args.allowed:
        permissions.hold("allow", args.allowed, "--allowedTools")
    if args.disallowed:
        permissions.hold("deny", args.disallowed, "--disallowedTools")
        permissions.remove(args.disallowed)
    APPENDED_PROMPT = args.append_prompt or ""


def _parse_args(argv: list) -> argparse.Namespace:
    """Answer `--help` and `--version`, and take the session to pick up from.

    Almost everything is a slash command once the harness is running; what
    cannot be is which conversation to open, because by the time there is a
    prompt to type at, a new one has already been started. So the two ways of
    naming one live here: `--resume` for a session you can name, and `-c` for
    the one you were last in, in this directory.

    Both spellings of each are accepted. `-resume` is the single dash the
    request was written with, and `--resume` is what anyone who has used
    another CLI will reach for first; refusing either would be pedantry.
    """
    parser = argparse.ArgumentParser(
        prog="aetheris",
        description="A terminal AI assistant built for small local models.",
        epilog="Run with no arguments to start a new session. Everything else is a "
               "slash command inside it - type /help there for the list.")
    parser.add_argument("-V", "--version", action="version",
                        version=f"aetheris {__version__}")
    picked = parser.add_mutually_exclusive_group()
    picked.add_argument("-r", "-resume", "--resume", metavar="ID", dest="resume",
                        help="resume a saved session by id or title (see /sessions)")
    picked.add_argument("-c", "-continue", "--continue", dest="continue_here",
                        action="store_true",
                        help="resume the newest session last worked on in this directory")
    headless = parser.add_argument_group("one prompt, no prompt box")
    headless.add_argument("-p", "--print", dest="prompt", nargs="?", const="",
                          default=None, metavar="PROMPT",
                          help="answer PROMPT and exit. Piped input is read too, and "
                               "appended to it; with no PROMPT it is the whole prompt")
    headless.add_argument("--json", dest="json_out", action="store_true",
                          help="with -p: print the answer as JSON - its text, the tool "
                               "calls, tokens and seconds")
    headless.add_argument("--output-format", dest="output_format",
                          choices=("text", "json", "stream-json"), default=None,
                          help="with -p: text (the default), json (as --json), or "
                               "stream-json - one JSON object per line as the turn "
                               "runs: text, tool_use, tool_result, then result")
    headless.add_argument("--auto-allow", dest="auto_allow", action="store_true",
                          help="with -p: run every tool without asking, as /automode on "
                               "does. Without it a tool that needs approval is refused "
                               "unless there is a terminal to ask at")
    headless.add_argument("--verbose", dest="verbose", action="store_true",
                          help="with -p: draw the turn on stderr as it runs - the "
                               "thinking, the tool calls, the token counts")
    headless.add_argument("--model", dest="model", metavar="MODEL",
                          help="with -p: run on this model, or provider:model, for this "
                               "run only - nothing saved changes")
    headless.add_argument("--max-turns", dest="max_turns", type=int, metavar="N",
                          help="with -p: stop after N requests to the model")
    rules = parser.add_argument_group("for this run only, -p or not")
    rules.add_argument("--allowedTools", "--allowed-tools", dest="allowed", nargs="+",
                       default=[], metavar="RULE",
                       help="permission rules that run without asking, e.g. "
                            "\"Bash(git log *)\" Read")
    rules.add_argument("--disallowedTools", "--disallowed-tools", dest="disallowed",
                       nargs="+", default=[], metavar="RULE",
                       help="deny rules; a bare tool name also takes the tool out of the "
                            "model's sight, e.g. Edit \"Bash(rm *)\"")
    rules.add_argument("--append-system-prompt", dest="append_prompt", default="",
                       metavar="TEXT", help="text added to the end of the system prompt")
    args = parser.parse_args(argv)
    if args.prompt is None and (args.json_out or args.auto_allow or args.verbose
                                or args.output_format or args.model
                                or args.max_turns is not None):
        parser.error("--json, --output-format, --auto-allow, --verbose, --model and "
                     "--max-turns only mean something with -p")
    if args.max_turns is not None and args.max_turns < 1:
        parser.error("--max-turns takes a number of 1 or more")
    args.allowed, args.disallowed = _rule_list(args.allowed), _rule_list(args.disallowed)
    for rule in args.allowed + args.disallowed:
        problem = permissions.rule_problem(rule)
        if problem:
            parser.error(f"the rule {rule!r} cannot be used: {problem}")
    if args.json_out and args.output_format not in (None, "json"):
        parser.error("--json is --output-format json; give one or the other")
    if args.output_format == "json":
        args.json_out = True
    return args


# ---------------------------------------------------------------------------
# headless: `aetheris -p "..."`
# ---------------------------------------------------------------------------
#
# One prompt in, one answer out, and nothing drawn for a person to look at - so
# a script, a pipe or a CI job can use the harness, and a benchmark can run the
# same request fifty times and count. What the turn would have drawn - spinner,
# thinking, the streamed reply, the token line - is dropped (`--verbose` sends it
# to stderr); an approval or a warning still reaches stderr, since someone has
# to answer it. stdout carries the answer alone, or the JSON, so it can be
# piped on.

def _stdin_was_given(stdin) -> bool:
    """Whether stdin is a pipe or a file - something somebody meant to send.

    Not merely "not a terminal": a job runner can leave stdin as a socket that
    never closes, and reading that waits for ever for input nobody will send.
    """
    try:
        mode = os.fstat(stdin.fileno()).st_mode
    except (AttributeError, OSError, ValueError):
        return False
    return stat.S_ISFIFO(mode) or stat.S_ISREG(mode)


def _headless_prompt(given: str, stdin=None) -> str:
    """`-p`'s argument and whatever was piped in, in that order."""
    stdin = sys.stdin if stdin is None else stdin
    piped = ""
    if stdin is not None and (_stdin_was_given(stdin)
                              or (not given.strip() and not stdin.isatty())):
        piped = stdin.read()
    return "\n\n".join(part.strip("\n") for part in (given, piped) if part.strip())


async def run_headless(prompt: str, resume_id: str = "", model: str = "") -> dict:
    """Answer one prompt as a turn of its own. Returns what `--json` prints.

    The same turn the prompt box runs - context management, deepthink when it
    is on, auto-verify, auto-commit, the permission rules - without the box.
    The session is saved like any other, so `aetheris -c` can carry it on.
    """
    paths.close_home()
    providers.apply_startup()
    _settle_trust(ask=False)
    _report_mcp_problems(_connect_mcp_servers())
    if model:
        # `--model`: bound to this run's context, as a sub-agent's provider is,
        # so nothing saved moves.
        try:
            providers.BOUND.set(providers.for_agent(model))
        except (ValueError, KeyError) as refused:
            raise RuntimeError(f"--model {model}: {refused}") from None
    provider = providers.current()
    if provider.drives_turns:
        raise RuntimeError(f"{provider.label} runs its own agent loop; -p needs a "
                           f"model this harness drives. /connect another one first.")
    problem = provider.ready()
    if problem:
        # `/model` and `/connect` exist only in a session; say where to type them.
        raise RuntimeError(f"{provider.label} is not ready: {problem}. "
                           f"Fix it in an interactive session - run aetheris, then "
                           f"{'/model' if 'not pulled' in problem else '/connect'} - "
                           f"and run -p again.")

    messages: list[dict] = [{"role": "system", "content": _compose_system_prompt()}]
    session_id = None
    if resume_id:
        messages = _adopt_session(load_session(resume_id))
        session_id = resume_id

    # `aetheris -p "/review staged"`: one of the person's own commands works
    # here as it does at the prompt. A built-in does not - there is no session
    # to run it in.
    expanded, custom = commands.expand(prompt, tui.reserved_names())
    if custom is not None:
        prompt = expanded
    submitted = hooks.run_event("UserPromptSubmit", {"prompt": prompt})
    if submitted.block or submitted.stop:
        raise RuntimeError(f"a UserPromptSubmit hook dropped the prompt: {submitted.reason}")
    if submitted.context:
        prompt += f"\n\n[Hook context]\n{submitted.context}"
    config.next_turn()
    transcript.start(prompt)
    first_request = len(config.token_history)
    messages.append({"role": "user", "content": config.safe_text(prompt)})
    session_id = save_session(messages, session_id)
    from aetheris import events
    events.emit("start", session=session_id or "", provider=provider.name,
                model=provider.model or config.MODEL)
    tools.call_log = []
    started = time.time()
    outcome = "error"
    try:
        if config.DEEPTHINK:
            text = await deepthink.run(messages)
        else:
            await manage_context(messages)
            text = await _stop_hooks(messages, await chat_turn(messages))
        outcome = "done"
    finally:
        calls, tools.call_log = tools.call_log, None
        session_id = save_session(messages, session_id)
        _run_turn_end_hooks(outcome)
        mcp_client.shutdown()
    used = config.token_history[first_request:]
    prompt_tokens = sum(entry.get("prompt", 0) or 0 for entry in used)
    completion_tokens = sum(entry.get("completion", 0) or 0 for entry in used)
    return {
        "text": strip_thinking(text or "").strip(),
        "tool_calls": calls,
        "tokens": {"prompt": prompt_tokens, "completion": completion_tokens,
                   "total": prompt_tokens + completion_tokens, "requests": len(used)},
        "seconds": round(time.time() - started, 2),
        "provider": provider.name,
        "model": provider.model or config.MODEL,
        "session": session_id or "",
    }


def _headless(args: argparse.Namespace, resume_id: str) -> int:
    """`-p`: print the answer, or the JSON, and return the exit status."""
    prompt = _headless_prompt(args.prompt or "")
    if not prompt:
        print("aetheris: -p was given nothing to answer - pass a prompt, or pipe one in.",
              file=sys.stderr)
        return 2
    if args.auto_allow:
        config.AUTO_ALLOW = True
    llm_client.MAX_REQUESTS, llm_client.requests_made = args.max_turns or 0, 0
    out = sys.stdout
    streaming = getattr(args, "output_format", None) == "stream-json"
    if streaming:
        from aetheris import events

        def send(event: dict) -> None:
            # Written past the redirect below, and flushed per line: a reader
            # that waits for a buffer to fill sees nothing until the end.
            out.write(json.dumps(event, ensure_ascii=False, default=str) + "\n")
            out.flush()
        events.listen(send)
    problems = tui.file_problems()
    if config.MCP_ENABLED:
        mcp_client.load_servers()       # at the prompt `_report_mcp_problems` says these
        problems += mcp_client.load_servers.errors
    for problem in problems:
        print(f"aetheris: {problem}", file=sys.stderr)
    report, error, status = {}, "", 0
    # "Tool call limit reached - carry on?" has nobody to answer it here: input
    # is closed, so it was always a no, and a run stopped after ten calls.
    # --max-turns is -p's ceiling, as it is Claude Code's.
    calls_limit, config.MAX_TOOL_CALLS = config.MAX_TOOL_CALLS, 0
    try:
        # The turn draws for a person. Under -p nobody is watching it draw,
        # only waiting for the answer - see `config.HeadlessOutput`.
        with contextlib.redirect_stdout(
                config.HeadlessOutput(sys.stderr, verbose=args.verbose)):
            report = asyncio.run(run_headless(prompt, resume_id, args.model or ""))
    except (KeyboardInterrupt, asyncio.CancelledError):
        error, status = "interrupted", 130
    except Exception as e:
        error, status = str(e) or type(e).__name__, 1
    finally:
        config.MAX_TOOL_CALLS = calls_limit
    if not error and llm_client.stopped_at_limit:
        error, status = f"stopped at --max-turns {args.max_turns}", 1
    if streaming:
        events.listen(None)
        report = report or {"text": "", "tool_calls": [], "tokens": {}, "seconds": 0}
        report["error"] = error
        send({"type": "result", **report})
    elif args.json_out:
        report = report or {"text": "", "tool_calls": [], "tokens": {}, "seconds": 0}
        report["error"] = error
        print(json.dumps(report, ensure_ascii=False, default=str), file=out)
    else:
        if report.get("text"):
            print(report["text"], file=out)
        if error:
            print(f"aetheris: {error}", file=sys.stderr)
    out.flush()
    return status


def _session_to_resume(args: argparse.Namespace) -> str:
    """The session id the command line asks for, or "" for a new conversation.

    Neither flag falls back to a fresh session when it cannot find one, and
    neither guesses between candidates: being dropped into an empty prompt when
    you asked to continue something is how an afternoon's context gets lost
    quietly. Both say what they looked for and stop.
    """
    if getattr(args, "continue_here", False):
        here = os.getcwd()
        sid = latest_in_dir(here)
        if not sid:
            print(f"\n  {S.ERR}✗ No saved session was last worked on here:{S.R} {S.WHITE}{here}{S.R}")
            print(f"  {S.GRAY}Run with no arguments to start one, or name another with "
                  f"{S.ACCENT}--resume <id>{S.GRAY}.{S.R}\n")
            raise SystemExit(1)
        return sid

    query = (args.resume or "").strip()
    if not query:
        return ""
    matches = find_sessions(query)
    if not matches:
        print(f"\n  {S.ERR}✗ No saved session matches: {query}{S.R}")
        print(f"  {S.GRAY}Sessions are listed by {S.ACCENT}/sessions{S.GRAY} inside one.{S.R}\n")
        raise SystemExit(1)
    if len(matches) > 1:
        print()
        _show_ambiguous(query, matches, "Re-run with one of the ids above.")
        raise SystemExit(1)
    return matches[0][0]


def _command_again(args: argparse.Namespace, session_id: str) -> list:
    """The command line that starts this program again, in that session.

    How Python was started is kept as it was - the script, or `-m` - and the
    options are written anew from what they were read as.
    """
    python = sys.orig_argv[1:len(sys.orig_argv) - len(sys.argv[1:])]
    command = [sys.executable, *python]
    if args.allowed:
        command += ["--allowedTools", *args.allowed]
    if args.disallowed:
        command += ["--disallowedTools", *args.disallowed]
    if args.append_prompt:
        command.append(f"--append-system-prompt={args.append_prompt}")
    if session_id:
        command.append(f"--resume={session_id}")
    return command


def _start_again(command: list, session_id: str, handed: str) -> None:
    """Run `command` in this program's place. Returns only when it cannot start."""
    try:
        # Taking the process over skips what is to run at exit: the commands,
        # servers and sandbox labels of this session are ended there.
        atexit._run_exitfuncs()
    except Exception:
        pass
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.flush()
        except (OSError, ValueError, AttributeError):
            pass
    os.environ[_HANDED_OVER] = handed       # only now: not for what the above ran
    streams = sys.stdout, sys.__stdout__, sys.stderr
    try:
        if os.name != "nt":
            os.execv(command[0], command)
        # Windows has no such thing: its `execv` starts another process and
        # ends this one, and the shell takes the terminal back under both.
        # shortcut: every restart there leaves one more process waiting; have
        # the first start them all if somebody restarts by the dozen.
        signal.signal(signal.SIGINT, signal.SIG_IGN)        # Ctrl+C is the new one's
        # So is the screen, while threads of this one may still have a word.
        sys.stdout = sys.__stdout__ = sys.stderr = open(os.devnull, "w", encoding="utf-8")
        status = subprocess.call(command)
    except OSError as error:
        sys.stdout, sys.__stdout__, sys.stderr = streams
        print(f"  {S.ERR}✗ Could not start again: {error}{S.R}")
        print(f"  {S.GRAY}aetheris{f' --resume {session_id}' if session_id else ''} "
              f"picks it up.{S.R}\n")
        return
    raise SystemExit(status)


def cli() -> None:
    """The `aetheris` command, and what `python -m aetheris` runs.

    `main()` is a coroutine, and a console-script entry point has to be an
    ordinary function - so the event loop and the two exits that are not errors
    are handled here rather than under `__main__`, where an installed copy
    would never reach them.
    """
    paths.search_path_only()        # before git, or anything else, is started
    shell_session.exit_on_signals()
    _use_utf8_output()
    _take_over()                    # out of the environment before anything runs in it
    config.back_up_settings()
    args = _parse_args(sys.argv[1:])
    # Before anything is started, and before the first turn can ask to run a
    # command: what this does to the machine it is on. Asked once per machine.
    # Into stderr under -p, where stdout is the answer and nothing else.
    if not terms.require(sys.stderr if args.prompt is not None else None):
        raise SystemExit(1)
    # Resolved here rather than inside `main()`: a name that matches nothing, or
    # matches several, is a mistake in the command that was typed, and the place
    # to answer it is before a screen has been cleared and servers started.
    with contextlib.redirect_stdout(sys.stderr if args.prompt is not None else sys.stdout):
        resume_id = _session_to_resume(args)
    _apply_run_flags(args)
    if args.prompt is not None:
        raise SystemExit(_headless(args, resume_id))
    try:
        asyncio.run(main(resume_id))
    except (KeyboardInterrupt, asyncio.CancelledError):
        # The second Ctrl+C, pressed where nothing was listening for the first.
        print(f"\n\n  {S.GRAY}Goodbye!{S.R}\n")
    except Exception as e:
        print(f"\n  {S.ERR}✗ Unexpected error: {e}{S.R}")
        return
    if _restart is not None:
        _start_again(_command_again(args, _restart), _restart, _handed)


if __name__ == "__main__":
    cli()
