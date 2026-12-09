"""The person's own slash commands: a markdown file in a commands directory is `/<name>`.

The body is the message, `$ARGUMENTS` and `$1`..`$9` take what was typed after
the name, a project's file wins over the person's, and no file can take over a
built-in command.
"""
import atexit
import contextlib
import io
import os
import shutil
import sys
import tempfile
tempfile.tempdir = tempfile.mkdtemp(prefix="commands-run-")  # every temp path below lands here
atexit.register(shutil.rmtree, tempfile.tempdir, ignore_errors=True)

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
HOME = tempfile.mkdtemp(prefix="commands-home-")
os.environ["AETHERIS_HOME"] = HOME
from aetheris import config
config.SAVE_CHAT_HISTORY = False

from aetheris import app, commands, tui   # noqa: E402

failures = []


def check(label, ok, extra=""):
    if not ok:
        failures.append(label)
    print(f"  [{'ok  ' if ok else 'FAIL'}] {label}{f'  {extra}' if extra else ''}")


def write(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as handle:
        handle.write(text)


origin = os.getcwd()
work = tempfile.mkdtemp(prefix="commands-work-")
os.chdir(work)
USER = os.path.join(HOME, "commands")
PROJECT = os.path.join(work, ".aetheris", "commands")
reserved = tui.reserved_names()

write(os.path.join(USER, "review.md"),
      "---\ndescription: Review the staged diff\n---\nReview `git diff --cached` for $ARGUMENTS.\n")
write(os.path.join(USER, "notes.md"), "Write release notes from the git log.\n")
write(os.path.join(USER, "swap.md"), "Rename $1 to $2 everywhere.\n")
write(os.path.join(USER, "help.md"), "I would replace /help.\n")
write(os.path.join(USER, "Bad Name.md"), "x\n")
write(os.path.join(USER, "empty.md"), "---\ndescription: nothing\n---\n")

print("--- a file is a command ---")
found, problems = commands.discover(reserved)
check("each usable file is found", sorted(found) == ["notes", "review", "swap"], str(sorted(found)))
check("its description comes from the frontmatter",
      found["review"]["description"] == "Review the staged diff")
check("or, without one, from its first line",
      found["notes"]["description"] == "Write release notes from the git log.")
check("a built-in's name is refused, and said", "help" not in found
      and any("/help is a built-in" in p for p in problems), str(problems))
check("so is a name that is not one", any("Bad Name" in p for p in problems))
check("and a file with no prompt", any("empty.md" in p for p in problems))

print("\n--- what was typed goes in ---")
text, used = commands.expand("/review the security bits", reserved)
check("$ARGUMENTS is what follows the name",
      text == "Review `git diff --cached` for the security bits.", text)
check("and the command used is returned", used and used["name"] == "review")
text, _ = commands.expand("/swap old_name new_name", reserved)
check("$1 and $2 are its words", text == "Rename old_name to new_name everywhere.", text)
text, _ = commands.expand("/notes since v1.2", reserved)
check("a body without either has it added at the end",
      text == "Write release notes from the git log.\n\nsince v1.2", text)
text, _ = commands.expand("/REVIEW x", reserved)
check("the name is not case-sensitive", text.endswith("for x."), text)
check("a name with no file is not a command", commands.expand("/nosuch x", reserved) == ("", None))
check("nor is a built-in", commands.expand("/help", reserved) == ("", None))
check("nor a line that is not a command", commands.expand("review", reserved) == ("", None))

print("\n--- the project's own wins ---")
write(os.path.join(PROJECT, "review.md"), "Project review of $ARGUMENTS.\n")
found, _ = commands.discover(reserved)
check("the project's file is used", found["review"]["source"] == "project"
      and commands.expand("/review it", reserved)[0] == "Project review of it.")

print("\n--- the menu does not reread every file on every key ---")
reads = []
real_read = commands._read
commands._read = lambda path: reads.append(path) or real_read(path)
commands.discover(reserved)
commands.discover(reserved)
check("nothing changed, nothing read", reads == [], str(reads))
write(os.path.join(USER, "notes.md"), "Release notes, rewritten.\n")
os.utime(os.path.join(USER, "notes.md"), ns=(1, 1))
check("a changed file is read again",
      commands.discover(reserved)[0]["notes"]["description"] == "Release notes, rewritten.")
commands._read = real_read

print("\n--- the menu and /commands show them ---")
offered = {insert: meta for insert, _, meta in tui.complete_command("/re")}
check("typing / offers them, with what they do",
      offered.get("/review") == "Project review of $ARGUMENTS.", str(offered))
check("the built-ins are still offered first", "/rewind" in offered and "/remote" in offered)
check("the menu never offers a refused one",
      "/help" not in [i for i, _, m in tui.complete_command("/he") if "replace" in m])
out = io.StringIO()
with contextlib.redirect_stdout(out):
    app._show_commands()
check("/commands lists each with its source",
      "/review" in out.getvalue() and "(project)" in out.getvalue()
      and "/notes" in out.getvalue(), out.getvalue())
check("and the problems", "built-in" in out.getvalue())

print("\n--- a built-in matches its whole name, not a prefix of it ---")
import asyncio   # noqa: E402


class Chat:
    pass


chat = Chat()
chat.messages, chat.session_id, chat.mcp_servers = [{"role": "system", "content": "s"}], None, []
for line in ("/systemd keeps restarting nginx, why?", "/exporter config", "/loadtest x",
             "/skillset y"):
    config.CUSTOM_PERSONA = ""
    with contextlib.redirect_stdout(io.StringIO()):
        outcome = asyncio.run(app._slash_command(chat, line, line.lower()))
    check(f"{line.split()[0]} is not taken for a built-in", isinstance(outcome, app._Next)
          and config.CUSTOM_PERSONA == "" and not os.path.exists("er config"), repr(outcome))
write(os.path.join(USER, "skillset.md"), "Skill set for $ARGUMENTS.\n")
check("so a command of yours may begin like one",
      commands.expand("/skillset me", tui.reserved_names())[0] == "Skill set for me.")
config.CUSTOM_PERSONA = ""

print("\n--- a slash command nothing took is not sent to the model ---")


def unknown(line):
    said = io.StringIO()
    with contextlib.redirect_stdout(said):
        caught = app._unknown_command(line)
    return caught, said.getvalue()


caught, said = unknown("/hlep")
check("a typo is caught, with the command it was meant to be",
      caught and "Unknown command /hlep" in said and "/help" in said, said.strip())
caught, said = unknown("/model gpt-4o")
check("a built-in given an argument it does not take says so",
      caught and "/model takes no arguments" in said, said.strip())
caught, said = unknown("/resume")
check("/resume points at /sessions", caught and "/sessions" in said, said.strip())
# Whatever top-level directory this machine has: /tmp on Linux, /Windows on a C: drive.
top = next((name for name in sorted(os.listdir("/"))
            if os.path.isdir(os.path.join("/", name)) and name.isascii() and name.isalnum()), "")
check("a path that exists still goes to the model",
      bool(top) and unknown(f"/{top} 정리해줘")[0] is False, top)
check("so does a path with more than one part", unknown("/etc/hosts 봐줘")[0] is False)
check("and a line that is not a command", unknown("/ 이건 그냥 문장")[0] is False)
check("a pasted line break after the name is left for a custom command or the model",
      unknown("/rev\nplease check foo")[0] is False and unknown("/rev\tfoo")[0] is False)
os.makedirs(os.path.join(origin, "_t_reldir"), exist_ok=True)
here = os.getcwd()
os.chdir(origin)
try:
    check("a directory named relative to here still goes to the model",
          unknown("/_t_reldir 정리해줘")[0] is False)
finally:
    os.chdir(here)
    os.rmdir(os.path.join(origin, "_t_reldir"))
check("a Korean particle after a name makes it a sentence, not a command",
      unknown("/help가 뭐야")[0] is False and unknown("/api가 안돼")[0] is False)
caught, said = unknown("/api 가 안돼")
check("the refusal says how to send the line anyway", caught and "//" in said, said.strip())
scratch = tempfile.mkdtemp(prefix="cmd-dirs-")
os.makedirs(os.path.join(scratch, "model"))
os.chdir(scratch)
try:
    check("a folder named like a built-in does not wave its arguments through",
          unknown("/model gpt-4o")[0] is True)
finally:
    os.chdir(here)

print("\n--- a skill is a command too ---")
from aetheris import plugins, skills   # noqa: E402
write(os.path.join(HOME, "skills", "tidy", "SKILL.md"),
      "---\nname: tidy\ndescription: Keep things tidy\n---\nTidy up, then run `mv $1 $2`.\n")
write(os.path.join(HOME, "skills", "notes", "SKILL.md"),
      "---\nname: notes\ndescription: A skill named like a command file\n---\nSkill text.\n")
skills.discover_skills(force=True)
found, _ = commands.discover(reserved)
check("/<skill> is found", "tidy" in found and found["tidy"].get("skill") == "tidy", str(sorted(found)))
check("a command file of the same name wins", found["notes"].get("skill") is None)
text, used = commands.expand("/tidy off", reserved)
check("it sends the skill's instructions", used is not None and "[Skill: tidy]" in text
      and "Tidy up" in text, text[:200])
check("with what was typed as ARGUMENTS", text.endswith("ARGUMENTS: off"), text[-60:])
check("and leaves a $1 in its text alone", "mv $1 $2" in text, text)
text, _ = commands.expand("/tidy", reserved)
check("nothing typed adds no ARGUMENTS line", "ARGUMENTS" not in text)
for folder, name in (("spaced", "Mixed Case"), ("korean", "한글스킬"), ("helpish", "help")):
    write(os.path.join(HOME, "skills", folder, "SKILL.md"),
          f"---\nname: {name}\ndescription: d\n---\nBody.\n")
skills.discover_skills(force=True)
commands._cache["key"] = None
found, problems = commands.discover(reserved)
check("a skill name with spaces becomes a dashed command", "mixed-case" in found, str(sorted(found)))
check("one that cannot be a command is said, with how to load it",
      any("한글스킬" in p and "/skill 한글스킬" in p for p in problems), str(problems))
check("as is one a built-in shadows", any("'help'" in p and "built-in" in p for p in problems),
      str(problems))
for folder in ("spaced", "korean", "helpish"):
    shutil.rmtree(os.path.join(HOME, "skills", folder))
skills.discover_skills(force=True)
real_contributions = plugins.contributions
plugin_skills = os.path.join(work, "plug", "skills")
write(os.path.join(plugin_skills, "lazy", "SKILL.md"),
      "---\nname: lazy\ndescription: Be lazy\n---\nDo less.\n")
plugins.contributions = lambda kind: [("plugin:pony", plugin_skills)] if kind == "skills" else []
try:
    skills.discover_skills(force=True)
    found, _ = commands.discover(reserved)
    check("a plugin's skill is /<plugin>:<skill>", "pony:lazy" in found and "lazy" not in found,
          str(sorted(found)))
    text, used = commands.expand("/pony:lazy full", reserved)
    check("and runs the same way", used is not None and "Do less." in text
          and text.endswith("ARGUMENTS: full"))
finally:
    plugins.contributions = real_contributions
    skills.discover_skills(force=True)

os.chdir(origin)
print()
if failures:
    print(f"{len(failures)} FAILURE(S): {failures}")
    sys.exit(1)
print("command checks passed")
