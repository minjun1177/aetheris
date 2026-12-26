"""`/restart`: the same program again, in the same conversation.

What is checked: the new command line keeps the options of the old one and
swaps `-c` or `--resume` for the session at hand; what would be lost is asked
about first; it is not taken from the phone or from a loop; and what was to
run at exit has run by the time the new program starts, which gets this one's
place and whose exit code comes back.
"""
import asyncio
import atexit
import builtins
import os
import shutil
import subprocess
import sys
import tempfile
import types
tempfile.tempdir = tempfile.mkdtemp(prefix="restart-run-")  # every temp path below lands here
atexit.register(shutil.rmtree, tempfile.tempdir, ignore_errors=True)

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
os.environ["AETHERIS_HOME"] = tempfile.mkdtemp(prefix="restart-home-")

from aetheris import (app, background, checkpoint, config, connect, providers, remote,   # noqa: E402
                      scheduler, session, sidebar)

failures = []


def check(label, ok, extra=""):
    if not ok:
        failures.append(label)
    print(f"  [{'ok  ' if ok else 'FAIL'}] {label}{f'  {extra}' if extra else ''}")


def said_by(function, *args):
    lines, original = [], builtins.print
    builtins.print = lambda *a, **k: lines.append(" ".join(str(x) for x in a))
    try:
        result = function(*args)
    finally:
        builtins.print = original
    return "\n".join(lines), result


print("--- the command line that starts it again ---")
real = sys.argv, sys.orig_argv


def again(typed, session_id, before=("/x/bin/aetheris",)):
    """(the new command line, the options in it) when this one was `typed`."""
    sys.argv, sys.orig_argv = [before[-1], *typed], ["python", *before, *typed]
    try:
        command = app._command_again(app._parse_args(typed), session_id)
    finally:
        sys.argv, sys.orig_argv = real
    return command, app._parse_args(command[1 + len(before):])


command, args = again([], "")
check("nothing typed and nothing said yet: a fresh start",
      command == [sys.executable, "/x/bin/aetheris"], str(command))
command, args = again(["-c"], "fix-the-bug")
check("-c becomes this session", args.resume == "fix-the-bug" and not args.continue_here, str(command))
command, args = again(["--resume", "old one"], "new one")
check("and so does --resume", args.resume == "new one" and "old one" not in command, str(command))
command, args = again(["--allowedTools", "Bash(git log *)", "Read", "--disallowedTools", "Edit",
                       "--append-system-prompt", "-be brief"], "s")
check("the options for the run are kept",
      args.allowed == ["Bash(git log *)", "Read"] and args.disallowed == ["Edit"]
      and args.append_prompt == "-be brief" and args.resume == "s", str(command))
command, _ = again(["-c"], "s", before=("-I", "-m", "aetheris"))
check("Python's own options too", command[:4] == [sys.executable, "-I", "-m", "aetheris"], str(command))
# A flag added later that holds for an interactive run has to be passed on too.
known = {"help", "version", "resume", "continue_here", "prompt", "json_out", "output_format",
         "auto_allow", "verbose", "model", "max_turns", "allowed", "disallowed", "append_prompt"}
check("and there is no option this does not know of",
      set(vars(app._parse_args([]))) <= known, str(set(vars(app._parse_args([]))) - known))

print("\n--- the command ---")
left, asked, answers = [], [], []
app._shut_down = lambda: left.append(True)
real_ask, connect._ask = connect._ask, lambda prompt, *a, **k: asked.append(prompt) or answers.pop(0)
TALK = [{"role": "system", "content": "x"}, {"role": "user", "content": "hello"}]


def restart(messages, session_id=None):
    left.clear()
    asked.clear()
    app._restart = None
    chat = app._Chat(messages, session_id, [])
    _, outcome = said_by(asyncio.run, app._cmd_restart(chat, "/restart", "/restart"))
    return outcome


check("it is in the table", any(wanted("/restart") for wanted, _ in app._COMMANDS))
outcome = restart(TALK)
check("it saves the conversation and leaves as /exit does",
      outcome is app._LEAVE and left and not asked
      and [found[0] for found in session.list_sessions()] == [app._restart], str(app._restart))
check("with nothing said there is nothing to save or resume",
      restart(TALK[:1]) is app._LEAVE and app._restart == "" and len(session.list_sessions()) == 1)

scheduler.add_loop(600, "check the CI")
answers[:] = ["n"]
check("a loop would be lost, so it asks, and no stays",
      restart(TALK) is app._HANDLED and not left and app._restart is None and "1 " in asked[0], str(asked))
answers[:] = ["y"]
check("and yes goes", restart(TALK) is app._LEAVE and left)
answers[:] = [connect.Cancelled("")]
said, _ = said_by(asyncio.run, app._cmd_restart(app._Chat(TALK, None, []), "/restart", "/restart"))
check("Ctrl+C there has said Cancelled already, and nothing is added", said == "", said)
scheduler.clear()
background._jobs["b1"] = types.SimpleNamespace(id="b1", running=True)
answers[:] = [""]
check("a running job too; Enter alone is no", restart(TALK) is app._HANDLED and "job" in asked[0], str(asked))
background._jobs.clear()
config.SAVE_CHAT_HISTORY = False
answers[:] = ["n"]
check("and a conversation that is not being saved",
      restart(TALK) is app._HANDLED and "conversation" in asked[0], str(asked))
check("unless there is none", restart(TALK[:1]) is app._LEAVE and not asked)
config.SAVE_CHAT_HISTORY = True

real_write = session.atomic.write_json


def full_disk(*_, **__):
    raise OSError("No space left on device")


kept = session.save_session(TALK, None)
session.atomic.write_json = full_disk
answers[:] = ["n"]
check("and one whose last words could not be written",
      restart([*TALK, {"role": "assistant", "content": "new"}], kept) is app._HANDLED
      and "could not be saved" in asked[0], str(asked))
answers[:] = ["y"]
check("which starts afresh when there is no file at all, not in one with a name like it",
      restart(TALK) is app._LEAVE and app._restart == "", str(app._restart))
session.atomic.write_json = real_write
config.TDD_LOCK = True
answers[:] = ["n"]
check("and a /tdd that is armed", restart(TALK) is app._HANDLED and "/tdd" in asked[0], str(asked))
config.TDD_LOCK = False
real_running, remote.running = remote.running, lambda: True
answers[:] = ["n"]
check("and a phone's link", restart(TALK) is app._HANDLED and "remote" in asked[0], str(asked))
remote.running = real_running
if os.name != "nt":                 # Windows refuses to delete a process's working folder
    came_from, gone = os.getcwd(), tempfile.mkdtemp()
    os.chdir(gone)
    os.rmdir(gone)
    check("where the folder is gone it stays, for it could not start there",
          restart(TALK[:1]) is app._HANDLED and not left)
    os.chdir(came_from)
connect._ask = real_ask

real_driven, remote.driven = remote.driven, lambda: True
check("the phone cannot, as it cannot /exit", said_by(app._refused_from_remote, "/restart")[1])
remote.driven = real_driven
check("nor can a loop", said_by(app._schedulable, "/restart")[1] is False)

print("\n--- what the session had switched goes along ---")
# Saved: nothing is asked, the remote is on. Switched the other way for this session.
config.set_setting("AUTO_ALLOW", "on")
config.set_setting("REMOTE_ENABLED", "on")
config.set_setting("NUM_CTX", "16384")
config.AUTO_ALLOW, config.PLANMODE, config.GIT_AUTO_COMMIT = False, True, False
config.REMOTE_ENABLED = False                # as /remote off leaves it
config.ADDED_DIRS[:] = [tempfile.gettempdir()]
app._session_start_head, mine = "abc123", checkpoint._MINE
providers.load_state()["active"], providers._active = "anthropic", None
providers.settings_for("anthropic")["model"] = "claude-x"
handed = app.json.loads(app.json.dumps(app._handed_over()))
check("only what differs from the saved settings",
      handed["settings"] == {"AUTO_ALLOW": False, "GIT_AUTO_COMMIT": False, "PLANMODE": True,
                             "REMOTE_ENABLED": False}, str(handed["settings"]))
# As a new process has them, with a setting edited in between.
config.AUTO_ALLOW, config.PLANMODE, config.GIT_AUTO_COMMIT = True, False, True
config.REMOTE_ENABLED, config.NUM_CTX = True, 8192
config.ADDED_DIRS[:], app._session_start_head, checkpoint._MINE = [], None, "other"
providers.load_state()["active"], providers._active = "ollama", None
os.environ[app._HANDED_OVER] = app.json.dumps(handed)
app._take_over()
check("approvals stay on, and plan mode with them",
      not config.AUTO_ALLOW and config.PLANMODE and not config.GIT_AUTO_COMMIT)
check("a remote that was closed stays closed", config.REMOTE_ENABLED is False)
check("a setting that was not switched is as its file says now", config.NUM_CTX == 8192)
check("the added folders, /undo and /diff go on from where they were",
      config.ADDED_DIRS == [tempfile.gettempdir()] and checkpoint._MINE == mine
      and app._session_start_head == "abc123")
check("so do the provider and its model, whatever another window chose since",
      (providers.current().name, providers.current().model) == ("anthropic", "claude-x"),
      str((providers.current().name, providers.current().model)))
check("nothing the program runs sees it", app._HANDED_OVER not in os.environ)
# Another window chose a provider that costs money, and something here (/backup,
# for one) read the file again. This session is still where it was.
providers.load_state()["active"], providers._active = "ollama", None
providers.settings_for("ollama").pop("model", None)
used = providers.current().model
with open(providers.CONFIG_PATH, "w", encoding="utf-8") as handle:
    app.json.dump({"active": "anthropic", "providers": {"anthropic": {"model": "claude-x"},
                                                        "ollama": {"model": "other:70b"}}}, handle)
providers.load_state(force=True)
check("another window's provider and model are not taken up, not even where none was saved here",
      used and app._handed_over()["provider"] == ["ollama", used], str(app._handed_over()["provider"]))
app._restored_providers = True
check("after a /restore the file's are, which is what it was for", app._handed_over()["provider"] is None)
app._restored_providers = False
os.remove(providers.CONFIG_PATH)
providers.load_state(force=True)

config.CUSTOM_PERSONA, config.SESSION_TITLE = "Be terse", "My title"
handed = app.json.dumps(app._handed_over())
config.CUSTOM_PERSONA, config.SESSION_TITLE = "", ""
os.environ[app._HANDED_OVER] = handed
app._take_over()
check("a persona and a title go along with nothing said yet, when no file holds them",
      (config.CUSTOM_PERSONA, config.SESSION_TITLE) == ("Be terse", "My title"))
config.CUSTOM_PERSONA, config.SESSION_TITLE = "", ""

config.set_setting("AUTO_ALLOW", "on")
real_write = config.atomic.write_json
config.atomic.write_json = full_disk
_, said = config.set_setting("AUTO_ALLOW", "off")
config.atomic.write_json = real_write
check("a /set that could not be written is one for this session, and goes along as that",
      "this session only" in said and app._handed_over()["settings"].get("AUTO_ALLOW") is False,
      f"{said} {app._handed_over()['settings']}")
config.set_setting("AUTO_ALLOW", "default")
config.SETTINGS_PROBLEMS.clear()
for odd in ("{not json", "[]", '{"settings": {"NO_SUCH": 1, "NUM_CTX": "lots"}}'):
    os.environ[app._HANDED_OVER] = odd
    app._take_over()
check("and one that cannot be read stops nothing", config.NUM_CTX == 8192)
check("but is said in the banner, for the screen is cleared before it",
      len(config.SETTINGS_PROBLEMS) >= 3 and all("restart" in said for said in config.SETTINGS_PROBLEMS)
      and any("NUM_CTX" in said for said in config.SETTINGS_PROBLEMS), str(config.SETTINGS_PROBLEMS))
config.SETTINGS_PROBLEMS.clear()
for name in ("AUTO_ALLOW", "REMOTE_ENABLED", "NUM_CTX", "PLANMODE", "GIT_AUTO_COMMIT"):
    config.set_setting(name, "default")
config.ADDED_DIRS[:], providers._active = [], None
providers.load_state()["active"] = "ollama"

print("\n--- and `cli` does it ---")
real_main, real_start, real_terms = app.main, app._start_again, app.terms.require
started = []


async def session_that(ends):
    app._restart = ends


for ends, expected in ((None, 0), ("my-session", 1), ("", 1)):
    started.clear()
    app.main = lambda resume, ends=ends: session_that(ends)
    app._start_again = lambda command, name, handed: started.append((command, name, handed))
    app.terms.require = lambda *a: True
    sys.argv, sys.orig_argv = ["/x/aetheris"], ["python", "/x/aetheris"]
    app.cli()
    sys.argv, sys.orig_argv = real
    check(f"after a session that ends with {ends!r}: {expected} new one",
          len(started) == expected and (not started or started[0][1] == ends), str(started))
app.main, app._start_again, app.terms.require = real_main, real_start, real_terms

sidebar._drawn = True
config._sidebar_held = False
config.sidebar_capable = lambda: True
sidebar._erase_on_exit()
check("the old one draws no more panels, for on Windows it is still there, waiting",
      not config.sidebar_shown(os.terminal_size((200, 50))) and not sidebar._drawn)

print("\n--- the new program in place of this one ---")
script = os.path.join(tempfile.gettempdir(), "again.py")
with open(script, "w", encoding="utf-8") as handle:
    handle.write(f"""import atexit, os, sys, threading, time
sys.path.insert(0, {ROOT!r})
if sys.argv[-1:] == ["second"]:
    time.sleep(1)
    print("second", os.getpid(), os.environ.get("AETHERIS_RESTARTED"), flush=True)
    sys.exit(7)
from aetheris import app
atexit.register(lambda: print("cleaned", os.environ.get("AETHERIS_RESTARTED"), flush=True))
threading.Thread(target=lambda: [time.sleep(0.5), print("left over", flush=True)], daemon=True).start()
print("first", os.getpid(), flush=True)
if sys.argv[1:] == ["windows"]:
    app.os.name = "nt"          # the way taken there: this one waits for the new one
app._start_again([sys.executable, sys.argv[0], "second"], "", "what is handed over")
""")
done = subprocess.run([sys.executable, script], capture_output=True, text=True, timeout=60)
rows = [row.split() for row in done.stdout.splitlines()]
check("what runs at exit runs first, and once",
      [row[0] for row in rows] == ["first", "cleaned", "second"], done.stdout + done.stderr)
check("its exit code is the one that comes back", done.returncode == 7, str(done.returncode))
check("only the new program is handed the session's state, nothing run on the way out",
      rows[1] == ["cleaned", "None"] and rows[-1][2:] == ["what", "is", "handed", "over"], str(rows))
done = subprocess.run([sys.executable, script, "windows"], capture_output=True, text=True, timeout=60)
check("where the old one has to wait, nothing it still does reaches the screen",
      [row.split()[0] for row in done.stdout.splitlines()] == ["first", "cleaned", "second"]
      and done.returncode == 7, done.stdout + done.stderr)
if os.name != "nt":
    check("it is the same process", len(rows) == 3 and rows[0][1] == rows[2][1], str(rows))
    said, _ = said_by(app._start_again, [os.path.join(tempfile.gettempdir(), "gone")], "my-session", "{}")
    check("one that cannot be started says how to come back", "--resume my-session" in said, said)

print()
if failures:
    print(f"FAILED: {len(failures)}")
    sys.exit(1)
print("all passed")
