"""Claude Code's own skills and MCP servers: asked about once, and followed.

What a person sets up in Claude Code - a skill in `~/.claude/skills`, a server
from `claude mcp add` in `~/.claude.json` - is offered in the start-up
checklist, used only after a yes, switched with `/skills enable|disable` and
`/mcp enable`, and said once when Claude Code no longer has it.
"""
import asyncio
import contextlib
import io
import json
import os
import shutil
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
BASE = tempfile.mkdtemp(prefix="claudesetup-")
HOME = os.path.join(BASE, "home")             # where ~/.claude lives
STATE = os.path.join(BASE, "aetheris")        # AETHERIS_HOME
WORK = os.path.join(BASE, "work")
for folder in (HOME, STATE, WORK):
    os.makedirs(folder)
os.environ["HOME"] = HOME
os.environ["USERPROFILE"] = HOME
os.environ["AETHERIS_HOME"] = STATE

from aetheris import config          # noqa: E402
config.SAVE_CHAT_HISTORY = False
config.MCP_ENABLED = True
config.CLAUDE_COMPAT = True

from aetheris import app, claudesetup, mcp_client, picker, skills, tools, trust   # noqa: E402

failures = []


def check(label, ok, extra=""):
    if not ok:
        failures.append(label)
    print(f"  [{'ok  ' if ok else 'FAIL'}] {label}{f'  {extra}' if extra else ''}")


def write(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as handle:
        handle.write(text)


class Chat:
    pass


chat = Chat()
chat.messages, chat.session_id, chat.mcp_servers = [{"role": "system", "content": "s"}], None, []


def run(line):
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        asyncio.run(app._slash_command(chat, line, line.lower()))
    return out.getvalue()


def names(found):
    return sorted(f"{i.kind}:{i.name}" for i in found)


missing = os.path.join(BASE, "no-such-program")
write(os.path.join(HOME, ".claude", "skills", "tidy", "SKILL.md"),
      "---\nname: tidy\ndescription: Keep things tidy\n---\nTidy up.\n")
claude_json = {"mcpServers": {"search": {"command": missing, "args": ["--fast"]}},
               "projects": {WORK: {"mcpServers": {"local-db": {"command": missing}}},
                            os.path.join(BASE, "elsewhere"): {"mcpServers": {"other": {"command": missing}}}}}
write(os.path.join(HOME, ".claude.json"), json.dumps(claude_json))

cwd = os.getcwd()
os.chdir(WORK)
try:
    print("--- found, and nothing used before a yes ---")
    check("its skill and both of its servers that apply here",
          names(claudesetup.items()) == ["mcp:local-db", "mcp:search", "skill:tidy"],
          str(names(claudesetup.items())))
    check("all three are waiting to be asked", len(claudesetup.undecided()) == 3)
    check("the skill is not offered to the model yet", skills.get_skill("tidy") is None)
    mcp_client.load_servers(force=True)
    check("nor is either server started", mcp_client.get_server("search") is None)

    print("\n--- the start-up checklist ---")
    real_checklist, real_can_pick = picker.checklist, tools._can_pick
    shown = {}

    def fake_checklist(question, labels, notes=None, **_):
        shown["labels"] = list(labels)
        return {i for i, label in enumerate(labels) if "search" in label or "tidy" in label}

    picker.checklist, tools._can_pick = fake_checklist, (lambda: True)
    try:
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            app._settle_trust()
    finally:
        picker.checklist, tools._can_pick = real_checklist, real_can_pick
    check("each one is a row of its own", len(shown.get("labels", [])) == 3, str(shown))
    check("named as Claude Code's", all("Claude Code" in l for l in shown.get("labels", [])))
    check("the server's command is shown before the answer", "--fast" in out.getvalue())
    check("an unchecked one says how to turn it on later",
          "/mcp enable local-db turns it on" in out.getvalue(), out.getvalue()[-400:])
    check("nothing is left to ask", claudesetup.undecided() == [])
    check("the checked skill is offered now", skills.get_skill("tidy") is not None)
    search = mcp_client.get_server("search")
    check("the checked server is loaded", search is not None and search.state != "disabled")
    local = mcp_client.get_server("local-db")
    check("the unchecked one is loaded switched off, with the way back",
          local is not None and local.state == "disabled" and "/mcp enable local-db" in local.error,
          local and (local.state, local.error))

    print("\n--- changing one's mind ---")
    run("/mcp enable local-db")
    item = claudesetup.find("mcp", "local-db")
    check("/mcp enable approves a declined Claude Code server", claudesetup.decision(item) is True)
    check("and tries it", mcp_client.get_server("local-db").state == "failed",
          mcp_client.get_server("local-db").state)
    run("/skills disable tidy")
    check("/skills disable takes a Claude Code skill away", skills.get_skill("tidy") is None)
    out = run("/skills")
    check("/skills names it as switched off", "said no to: tidy" in out, out[-300:])
    run("/skills enable tidy")
    check("/skills enable brings it back", skills.get_skill("tidy") is not None)
    out = run("/skills enable nothing-here")
    check("a name Claude Code does not have is refused", "No Claude Code skill" in out, out)

    print("\n--- a changed command is asked about again ---")
    claude_json["mcpServers"]["search"]["args"] = ["--slow"]
    write(os.path.join(HOME, ".claude.json"), json.dumps(claude_json))
    check("the server is undecided again", names(claudesetup.undecided()) == ["mcp:search"],
          str(names(claudesetup.undecided())))
    check("and its old answer, for a spec that is gone, is not reported as gone",
          claudesetup.forget_gone() == [])

    print("\n--- one Aetheris already defines is not asked about ---")
    write(mcp_client.USER_CONFIG_FILE, json.dumps({"mcpServers": {"search": {"command": missing}}}))
    check("its own definition wins, so there is nothing to ask", claudesetup.undecided() == [])
    os.remove(mcp_client.USER_CONFIG_FILE)

    print("\n--- gone from Claude Code ---")
    shutil.rmtree(os.path.join(HOME, ".claude", "skills", "tidy"))
    del claude_json["projects"][WORK]
    write(os.path.join(HOME, ".claude.json"), json.dumps(claude_json))
    gone = claudesetup.forget_gone()
    check("what was in use and is gone is said", gone == ["Claude Code MCP server local-db",
                                                         "Claude Code skill tidy"], str(gone))
    check("once", claudesetup.forget_gone() == [])
    check("and its answer is forgotten",
          not any(k.startswith("claude-skill:tidy") for k in trust.plugin_decisions()))
    out = io.StringIO()
    claude_json["projects"][WORK] = {"mcpServers": {"gone-again": {"command": missing}}}
    write(os.path.join(HOME, ".claude.json"), json.dumps(claude_json))
    claudesetup.remember(claudesetup.find("mcp", "gone-again"), True)
    del claude_json["projects"][WORK]
    write(os.path.join(HOME, ".claude.json"), json.dumps(claude_json))
    with contextlib.redirect_stdout(out):
        app._settle_trust(ask=False)
    check("start-up says it in one line", "Gone from Claude Code" in out.getvalue()
          and "gone-again" in out.getvalue(), out.getvalue())

    print("\n--- a plugin uninstalled in Claude Code ---")
    plugin_root = os.path.join(HOME, ".claude", "plugins", "cache", "mk", "neat", "1.0")
    write(os.path.join(plugin_root, ".claude-plugin", "plugin.json"),
          json.dumps({"name": "neat", "version": "1.0"}))
    installed = os.path.join(HOME, ".claude", "plugins", "installed_plugins.json")
    write(installed, json.dumps({"version": 2, "plugins": {"neat@mk": [
        {"scope": "user", "installPath": plugin_root, "version": "1.0"}]}}))
    write(os.path.join(HOME, ".claude", "settings.json"),
          json.dumps({"enabledPlugins": {"neat@mk": True}}))
    from aetheris import plugins   # noqa: E402
    neat = plugins.discover()[0]
    trust.remember_plugin(neat.key, True)
    write(os.path.join(HOME, ".claude", "settings.json"),
          json.dumps({"enabledPlugins": {"neat@mk": False}}))
    check("one only switched off there is not gone", claudesetup.forget_gone() == [])
    write(installed, json.dumps({"version": 2, "plugins": {}}))
    check("an uninstalled one is said", claudesetup.forget_gone() == ["Claude Code plugin neat"])
    check("once", claudesetup.forget_gone() == [])

    print("\n--- CLAUDE_COMPAT off ---")
    config.CLAUDE_COMPAT = False
    check("nothing of Claude Code's is read", claudesetup.items() == [])
    check("nor is ~/.claude.json a server file",
          all(source != "claude" for source, _ in mcp_client.config_paths()))
    config.CLAUDE_COMPAT = True
finally:
    mcp_client.shutdown()
    os.chdir(cwd)
    shutil.rmtree(BASE, ignore_errors=True)

print()
if failures:
    print(f"{len(failures)} FAILURE(S): {failures}")
    sys.exit(1)
print("claude setup checks passed")
