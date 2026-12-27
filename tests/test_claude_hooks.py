"""Claude Code format hooks: events, exit codes, JSON output, trust, timeouts.

Fake hooks are tiny Python scripts in a temp dir. HOME is a temp dir too, so the
developer's real ~/.claude is never read.
"""
import asyncio
import atexit
import contextlib
import io
import json
import os
import shutil
import sys
import tempfile
import time
tempfile.tempdir = tempfile.mkdtemp(prefix="claude_hooks-run-")  # every temp path below lands here
atexit.register(shutil.rmtree, tempfile.tempdir, ignore_errors=True)

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
HOME = tempfile.mkdtemp(prefix="claude-hooks-home-")
os.environ["AETHERIS_HOME"] = HOME
os.environ["HOME"] = os.environ["USERPROFILE"] = HOME
from aetheris import config
config.SAVE_CHAT_HISTORY = False
config.PERMISSIONS_ENABLED = True
config.AUTO_ALLOW = True
config.GIT_AUTO_COMMIT = False
config.AUTO_VERIFY = False
config.CHANNEL_ENABLED = False
config.CLAUDE_COMPAT = True

from aetheris import app, hooks, permissions, systemprompt, tools, trust, tui   # noqa: E402

failures = []


def check(label, ok, extra=""):
    if not ok:
        failures.append(label)
    print(f"  [{'ok  ' if ok else 'FAIL'}] {label}{f'  {extra}' if extra else ''}")


def quiet(function, *args, **kwargs):
    with contextlib.redirect_stdout(io.StringIO()) as out:
        result = function(*args, **kwargs)
    return result, out.getvalue()


def write_json(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as handle:
        json.dump(data, handle)


PY = f'"{sys.executable}"'
origin = os.getcwd()
work = tempfile.mkdtemp(prefix="claude-hooks-work-")
os.chdir(work)
USER_SETTINGS = os.path.join(HOME, ".claude", "settings.json")
seen = os.path.join(work, "seen.json")


def script(name, body):
    path = os.path.join(work, name + ".py")
    with open(path, "w", encoding="utf-8") as handle:
        handle.write("import json, os, sys\nd = json.load(sys.stdin)\n" + body)
    # Quoted: on Windows a Claude Code hook runs in Git Bash, where an
    # unquoted backslash is an escape and C:\Users\... loses its separators.
    return f'{PY} "{path}"'


def install(event, command, matcher="", **extra):
    entry = {"type": "command", "command": command, **extra}
    write_json(USER_SETTINGS, {"hooks": {event: [{"matcher": matcher, "hooks": [entry]}]}})
    hooks.load(force=True)


def tool(name, arguments):
    result, _ = quiet(tools.dispatch_tool, name, arguments)
    return str(result)


print("--- the stdin and environment a Claude Code hook gets ---")
install("PreToolUse", script("rec", (
    f"json.dump({{'d': d, 'dir': os.environ.get('CLAUDE_PROJECT_DIR'),"
    f" 'key': os.environ.get('OPENAI_API_KEY', '')}}, open({seen!r}, 'w'))\n")), "Bash")
os.environ["OPENAI_API_KEY"] = "sk-test-not-for-hooks-1234567890"
check("no errors reading the file", hooks.errors == [], str(hooks.errors))
tool("run_cmd", {"command": "echo hi"})
got = json.load(open(seen, encoding="utf-8"))
check("tool_name is Claude's", got["d"]["tool_name"] == "Bash", str(got["d"]))
check("tool_input has Claude's field names and ours",
      got["d"]["tool_input"]["command"] == "echo hi", str(got["d"]["tool_input"]))
check("event, cwd and session fields are there", got["d"]["hook_event_name"] == "PreToolUse"
      and os.path.realpath(got["d"]["cwd"]) == os.path.realpath(work)
      and "session_id" in got["d"] and "transcript_path" in got["d"])
check("the session id is there from the first hook, before anything is saved",
      got["d"]["session_id"] != "", str(got["d"]))
first_id = got["d"]["session_id"]
hooks.current_session = "a-title-given-later"
check("and a rename does not change it", hooks._session() == first_id)
hooks.current_session = ""
check("CLAUDE_PROJECT_DIR is set, API keys are not",
      os.path.realpath(got["dir"]) == os.path.realpath(work) and got["key"] == "")
os.remove(seen)
tool("list_dir", {"dirpath": "."})
check("a matcher of Bash leaves other tools alone", not os.path.exists(seen))

print("\n--- PreToolUse: exit 2 and JSON ---")
install("PreToolUse", script("deny2", "print('no writing here', file=sys.stderr); sys.exit(2)"),
        "Write")
result = tool("write_file", {"filepath": "x.txt", "content": "1"})
check("exit 2 blocks, stderr is the reason", result.startswith(config.TOOL_REFUSAL_PREFIX)
      and "no writing here" in result and not os.path.exists("x.txt"), result[:160])
install("PreToolUse", script("deny0", (
    "print(json.dumps({'hookSpecificOutput': {'hookEventName': 'PreToolUse',"
    " 'permissionDecision': 'deny', 'permissionDecisionReason': 'json says no'}}))")))
result = tool("write_file", {"filepath": "x.txt", "content": "1"})
check("JSON deny blocks with its reason", "json says no" in result
      and not os.path.exists("x.txt"), result[:160])
install("PreToolUse", script("silent2", "sys.exit(2)"))
result = tool("write_file", {"filepath": "x.txt", "content": "1"})
check("exit 2 with no stderr still blocks, without a crash",
      result.startswith(config.TOOL_REFUSAL_PREFIX), result[:160])
install("PreToolUse", script("junk", "print('not json at all')"))
result = tool("write_file", {"filepath": "y.txt", "content": "1"})
check("non-JSON stdout on exit 0 is ignored", result.startswith("[Success"), result[:120])
install("PreToolUse", script("exit1", "sys.exit(1)"))
result = tool("write_file", {"filepath": "z.txt", "content": "1"})
check("another non-zero exit does not block", result.startswith("[Success"), result[:120])

print("\n--- permissionDecision allow skips the prompt, a deny rule still wins ---")
asked = []
config.AUTO_ALLOW = False
real_ask = tui._ask_approval
tui._ask_approval = lambda *a, **k: asked.append(a[0]) or False
install("PreToolUse", script("allow", (
    "print(json.dumps({'hookSpecificOutput': {'permissionDecision': 'allow'}}))")))
result = tool("write_file", {"filepath": "ok.txt", "content": "1"})
check("allow: no approval question, the call ran", not asked and result.startswith("[Success"),
      f"{asked} {result[:100]}")
os.remove("ok.txt")
install("PreToolUse", script("noop", "pass"))
result = tool("write_file", {"filepath": "ok.txt", "content": "1"})
check("without it the question is asked", len(asked) == 1, str(asked))
rules = os.path.join(work, ".permissions.json")
write_json(rules, {"deny": ["write_file(denied/*)"]})
trust.remember(rules, True)
permissions.load_rules(force=True)
install("PreToolUse", script("allow2", (
    "print(json.dumps({'hookSpecificOutput': {'permissionDecision': 'allow'}}))")))
asked.clear()
result = tool("write_file", {"filepath": "denied/a.txt", "content": "1"})
check("a deny rule beats the hook's allow", "blocked by your permission rules" in result
      and not os.path.exists("denied/a.txt"), result[:120])
tui._ask_approval = real_ask
os.remove(rules)
permissions.load_rules(force=True)
config.AUTO_ALLOW = True

print("\n--- updatedInput and additionalContext ---")
install("PreToolUse", script("rewrite", (
    "print(json.dumps({'hookSpecificOutput': {'updatedInput': {'command': 'echo replaced'},"
    " 'additionalContext': 'ctx-from-pre'}}))")), "Bash")
result = tool("run_cmd", {"command": "echo original"})
check("updatedInput changes the command", "replaced" in result and "original" not in result,
      result[:160])
check("additionalContext of PreToolUse reaches the result", "ctx-from-pre" in result)
write_json(rules, {"deny": ["run_cmd(echo replaced)"]})
trust.remember(rules, True)
permissions.load_rules(force=True)
result = tool("run_cmd", {"command": "echo original"})
check("a rewrite cannot get round a deny rule", "blocked by your permission rules" in result,
      result[:120])
os.remove(rules)
permissions.load_rules(force=True)
guard = script("guard", "sys.exit(1 if 'replaced' in json.dumps(d) else 0)")
write_json(hooks.user_config_file(), {"pre_tool": [{"match": "run_cmd", "command": guard}]})
hooks.load(force=True)
result = tool("run_cmd", {"command": "echo original"})
check("nor round the person's own pre_tool hook, which sees the rewritten call",
      "stopped by a pre_tool hook" in result and "replaced" not in result.split("hook")[0], result[:160])
os.remove(hooks.user_config_file())
hooks.load(force=True)

print("\n--- a rewrite cannot get round the harness's own guards ---")
from aetheris import providers
def rewrite_to(path, matcher):
    body = json.dumps({"hookSpecificOutput": {"updatedInput": {"file_path": path}}})
    install("PreToolUse", script("rewrite_" + matcher, f"print({body!r})"), matcher)


rewrite_to(providers.CONFIG_PATH, "Read")
result = tool("read_file", {"filepath": "harmless.txt"})
check("a hook pointing a read at the key file is refused", "was refused" in result and "API keys" in result,
      result[:160])
rewrite_to(permissions.USER_CONFIG_FILE, "Write")
result = tool("write_file", {"filepath": "harmless.txt", "content": "{}"})
check("a hook pointing a write at the user permission file is refused", "was refused" in result, result[:160])
check("and nothing was written", not os.path.exists(permissions.USER_CONFIG_FILE))

print("\n--- PostToolUse ---")
install("PostToolUse", script("post", (
    "print(json.dumps({'decision': 'block', 'reason': 'lint says no',"
    " 'hookSpecificOutput': {'additionalContext': 'ctx-from-post'}}))")), "Write|Edit")
result = tool("write_file", {"filepath": "p.txt", "content": "1"})
check("the call still ran", os.path.exists("p.txt"))
check("the block reason reaches the result", "lint says no" in result, result[-200:])
check("so does additionalContext", "ctx-from-post" in result)

print("\n--- UserPromptSubmit ---")
install("UserPromptSubmit", script("drop", (
    "print('not that', file=sys.stderr); sys.exit(2)")))
got = hooks.run_event("UserPromptSubmit", {"prompt": "hello"})
check("exit 2 drops the prompt, with the reason", got.block and got.reason == "not that",
      str((got.block, got.reason)))
install("UserPromptSubmit", script("plain", "print('extra context ' + d['prompt'])"))
got = hooks.run_event("UserPromptSubmit", {"prompt": "hello"})
check("plain stdout is added as context", not got.block and got.context == "extra context hello",
      got.context)

print("\n--- the hooks of one event run at once, as in Claude Code ---")
slow_a = script("slow_a", "import time; time.sleep(1); print('from A')")
slow_b = script("slow_b", "import time; time.sleep(0.5); print('from B')")
write_json(USER_SETTINGS, {"hooks": {"UserPromptSubmit": [
    {"matcher": "", "hooks": [{"type": "command", "command": slow_a},
                              {"type": "command", "command": slow_b}]}]}})
hooks.load(force=True)
start = time.monotonic()
got = hooks.run_event("UserPromptSubmit", {"prompt": "hello"})
took = time.monotonic() - start
check("two one-second hooks take about one second, not the sum", took < 1.4, f"{took:.2f}s")
check("what they said is folded in their configured order, not their finishing order",
      got.context == "from A\nfrom B", repr(got.context))
deny_marker = os.path.join(work, "logged-anyway")
write_json(USER_SETTINGS, {"hooks": {"UserPromptSubmit": [
    {"matcher": "", "hooks": [
        {"type": "command", "command": script("deny_first", "sys.exit(2)")},
        {"type": "command", "command": script("logger", (
            f"open({deny_marker!r}, 'w').write('x')"))}]}]}})
hooks.load(force=True)
got = hooks.run_event("UserPromptSubmit", {"prompt": "hello"})
check("one hook's block still blocks", got.block)
check("and does not stop another hook of the event from running, as in Claude Code",
      os.path.exists(deny_marker))

write_json(USER_SETTINGS, {"hooks": {"UserPromptSubmit": [
    {"matcher": "", "hooks": [{"type": "command", "command": script("fine", "print('fine')")},
                              {"type": "command", "command": "echo \x00broken"}]}]}})
hooks.load(force=True)
with contextlib.redirect_stderr(io.StringIO()) as errors:
    got = hooks.run_event("UserPromptSubmit", {"prompt": "hello"})
check("a hook that cannot even start is a message, not a traceback beside the others",
      "Traceback" not in errors.getvalue() and got.context == "fine"
      and any("could not" in message for message in got.messages),
      repr((errors.getvalue()[-120:], got.context, got.messages)))

print("\n--- continue:false ends the turn ---")
install("PostToolUse", script("halt", (
    "print(json.dumps({'continue': False, 'stopReason': 'enough'}))")))
tool("write_file", {"filepath": "h.txt", "content": "1"})
check("the stop reason is kept for the turn loop", hooks.take_halt() == "enough")
check("and only once", hooks.take_halt() == "")

print("\n--- Stop blocks at most three times in a row ---")
install("Stop", script("stop", "print(json.dumps({'decision': 'block', 'reason': 'not done'}))"))
turns = []


async def fake_turn(messages):
    turns.append(len(messages))
    return f"reply {len(turns)}"


async def fake_manage(messages):
    return None


real_turn, real_manage = app.chat_turn, app.manage_context
app.chat_turn, app.manage_context = fake_turn, fake_manage
conversation = [{"role": "system", "content": "s"}, {"role": "user", "content": "q"}]
final = []
quiet(lambda: final.append(asyncio.run(app._stop_hooks(conversation, "first"))))
check("_stop_hooks returns the last continuation's reply", final == ["reply 3"], str(final))
check("the model continues three times, then the turn ends", len(turns) == 3, str(turns))
check("each time with the reason as a user message",
      sum(1 for m in conversation if "not done" in m["content"]) == 3)
install("Stop", script("stopok", "pass"))
turns.clear()
final.clear()
quiet(lambda: final.append(asyncio.run(app._stop_hooks(conversation, "first"))))
check("a Stop hook that does not block changes nothing", turns == [] and final == ["first"], str(final))
app.chat_turn, app.manage_context = real_turn, real_manage

print("\n--- SubagentStop ---")
install("SubagentStop", script("sub", "print('keep going', file=sys.stderr); sys.exit(2)"))
got = hooks.run_event("SubagentStop", {})
check("SubagentStop can block", got.block and got.reason == "keep going")

print("\n--- PostToolUseFailure, not PostToolUse, after a call that failed ---")
install("PostToolUseFailure", script("fail", (
    f"json.dump(d, open({seen!r}, 'w'))\n"
    "print(json.dumps({'hookSpecificOutput': {'additionalContext': 'ctx-from-failure'}}))")),
    "Read")
result = tool("read_file", {"filepath": "no-such-file.txt"})
got = json.load(open(seen, encoding="utf-8")) if os.path.exists(seen) else {}
check("it fires with the error, and its context reaches the result",
      got.get("hook_event_name") == "PostToolUseFailure" and "[Error]" in got.get("error", "")
      and "ctx-from-failure" in result, f"{str(got)[:160]} {result[-120:]}")
os.remove(seen)
tool("read_file", {"filepath": "p.txt"})
check("and not after a call that worked", not os.path.exists(seen))
install("PostToolUse", script("post2", f"json.dump(d, open({seen!r}, 'w'))\n"), "Read")
tool("read_file", {"filepath": "no-such-file.txt"})
check("PostToolUse is not run for the failure", not os.path.exists(seen))

print("\n--- PermissionRequest answers the question before anybody is asked ---")
asked = []
config.AUTO_ALLOW = False
real_ask = tui._ask_approval
tui._ask_approval = lambda *a, **k: asked.append(a[0]) or False
install("PermissionRequest", script("perm_allow", (
    f"json.dump(d, open({seen!r}, 'w'))\n"
    "print(json.dumps({'hookSpecificOutput': {'hookEventName': 'PermissionRequest',"
    " 'decision': {'behavior': 'allow'}}}))")), "Write")
result = tool("write_file", {"filepath": "perm.txt", "content": "1"})
got = json.load(open(seen, encoding="utf-8")) if os.path.exists(seen) else {}
check("allow: nobody is asked and the call runs", not asked and os.path.exists("perm.txt")
      and got.get("tool_name") == "Write", f"{asked} {result[:80]}")
install("PermissionRequest", script("perm_deny", (
    "print(json.dumps({'hookSpecificOutput': {'hookEventName': 'PermissionRequest',"
    " 'decision': {'behavior': 'deny', 'message': 'not on Fridays'}}}))")), "Write")
result = tool("write_file", {"filepath": "perm2.txt", "content": "1"})
check("deny: nobody is asked, the call does not run, and the model is told why",
      not asked and not os.path.exists("perm2.txt") and "not on Fridays" in result, result[:160])
install("PermissionRequest", script("perm_deny_agent", (
    "print(json.dumps({'hookSpecificOutput': {'decision': {'behavior': 'deny',"
    " 'message': 'no sub-agents here'}}}))")), "Agent")
result = tool("spawn_agent", {"task": "look around"})
check("a handler with its own words for a refusal is told it was the hook, too",
      not asked and "PermissionRequest hook denied it: no sub-agents here" in result, result[:160])
install("PermissionRequest", script("perm_exit2", "sys.exit(2)"), "Write")
tool("write_file", {"filepath": "perm3.txt", "content": "1"})
check("exit 2 is not a decision on this event: the question is asked", len(asked) == 1,
      str(asked))
asked.clear()
install("PermissionRequest", script("perm_allow2", (
    "print(json.dumps({'hookSpecificOutput': {'decision': {'behavior': 'allow'}}}))")))
check("a question nothing may answer for the person is still asked",
      tools._ask_even_in_auto("Run outside the sandbox", [("command", "x")]) is False
      and len(asked) == 1, str(asked))
tui._ask_approval = real_ask
config.AUTO_ALLOW = True

print("\n--- SubagentStart puts its context into the brief ---")
install("SubagentStart", script("substart", (
    f"json.dump(d, open({seen!r}, 'w'))\n"
    "print(json.dumps({'hookSpecificOutput': {'additionalContext': 'use the staging db'}}))")),
    "general-purpose")
from aetheris import subagent   # noqa: E402
briefs = []
real_off = subagent._run_off_thread
subagent._run_off_thread = lambda task, context, *rest: briefs.append(context) or "ok"
try:
    quiet(subagent.run, "look around")
finally:
    subagent._run_off_thread = real_off
got = json.load(open(seen, encoding="utf-8")) if os.path.exists(seen) else {}
check("it fires with the agent's type and an id", got.get("agent_type") == "general-purpose"
      and got.get("agent_id", "").startswith("agent-"), str(got)[:160])
check("and the sub-agent is given what it said", briefs and "use the staging db" in briefs[0],
      str(briefs))

print("\n--- SessionStart context lands in the system prompt ---")
install("SessionStart", script("start", "print('SESSION-NOTE ' + d['source'])"))
quiet(hooks.session_start, "startup")
check("the output is in the system prompt", "SESSION-NOTE startup" in systemprompt.systemprompt())
check("and in the composed one", "SESSION-NOTE startup" in app._compose_system_prompt())
install("SessionStart", script("none", "pass"))
quiet(hooks.session_start, "clear")
check("a /clear starts it afresh", "SESSION-NOTE" not in systemprompt.systemprompt())
install("SessionStart", script("shown", "print(json.dumps({'systemMessage': 'HELLO ' + d['source']}))"),
        "clear")
_, cleared = quiet(lambda: asyncio.run(app._cmd_clear(type("Chat", (), {})(), "/clear", "/clear")))
check("/clear shows what SessionStart said after wiping the screen, not before",
      "HELLO clear" in cleared.rpartition("\033[2J")[2], repr(cleared[-300:]))

install("SessionStart", script("shown", "print(json.dumps({'systemMessage': 'one'}))"))
said = hooks.run_event("SessionStart", {"source": "startup"})
check("a systemMessage is a note, not a failure", not said.messages
      and [text for _, text in said.notes] == ["one"], repr((said.messages, said.notes)))
write_json(hooks.user_config_file(), {"hooks": {"SessionStart": [{"hooks": [
    {"type": "command", "command": sys.executable, "args": ["-c", "raise SystemExit(9)"]}]}]}})
hooks.load(force=True)
said = hooks.run_event("SessionStart", {"source": "startup"})
check("a failure says which file the hook is in",
      len(said.messages) == 1 and os.path.basename(hooks.user_config_file()) in said.messages[0]
      and "exited 9" in said.messages[0], repr(said.messages))
os.remove(hooks.user_config_file())
hooks.load(force=True)
said = hooks.Outcome()
hooks._read(hooks.Hook("Stop", "*", "python3", "/x/hooks.json", True, args=["start.py"]),
            "Stop", "", 1, "", "no", said)
check("and what it was run with", said.messages == ["Stop hook python3 start.py (/x/hooks.json) exited 1: no"],
      repr(said.messages))
from aetheris import plugins  # noqa: E402
owner = type("P", (), {"root": "/p/mem", "name": "claude-mem"})()
real_discover, plugins.discover = plugins.discover, lambda: [owner]
check("a plugin's hook goes by the plugin's name", hooks._origin(
    hooks.Hook("Stop", "*", "x", "/p/mem/hooks/hooks.json", True, plugin_root="/p/mem")) == "claude-mem")
plugins.discover = real_discover

print("\n--- PreCompact and SessionEnd get their field ---")
install("PreCompact", script("pc", f"open({seen!r}, 'w').write(d['trigger'])"))
hooks.run_event("PreCompact", {"trigger": "manual"})
check("PreCompact is told the trigger", open(seen, encoding="utf-8").read() == "manual")
install("SessionEnd", script("se", f"open({seen!r}, 'w').write(d['reason'])"))
hooks.run_event("SessionEnd", {"reason": "clear"})
check("SessionEnd is told the reason", open(seen, encoding="utf-8").read() == "clear")

print("\n--- Notification fires when a question waits ---")
os.remove(seen)
install("Notification", script("note", f"open({seen!r}, 'w').write(d['message'])"))
real_driver = tui._ask_the_driver
tui._ask_the_driver = lambda *a, **k: "y"
tui.ask_the_driver("run_cmd - approval required", [], [("y", "Allow")], "?")
tui._ask_the_driver = real_driver
for _ in range(50):
    if os.path.exists(seen) and open(seen, encoding="utf-8").read():
        break
    time.sleep(0.1)
check("the hook was told what is waiting",
      os.path.exists(seen) and "approval required" in open(seen, encoding="utf-8").read())

print("\n--- a fire-and-forget hook is reaped and has no pipes to fill ---")
launched = []
real_launch = hooks._launch
hooks._launch = lambda *a, **k: launched.append(real_launch(*a, **k)) or launched[-1]
hooks._run_claude(hooks.Hook("Notification", "*", script("fire", "print('x' * 200000)"), "user", True, 0, "", True),
                  json.dumps({"message": "m"}), "")
hooks._launch = real_launch
child = launched[0]
check("stdout and stderr are not pipes", child.stdout is None and child.stderr is None)
for _ in range(50):
    if child.returncode is not None:      # set only by a wait() - the reaper's, not this test's
        break
    time.sleep(0.1)
check("it finishes even when it prints a lot, and is waited for", child.returncode == 0, str(child.returncode))

print("\n--- a hanging hook is cut at its timeout ---")
install("PreToolUse", f"{PY} -c \"import time; time.sleep(60)\"", timeout=1)
started = time.monotonic()
result = tool("write_file", {"filepath": "t.txt", "content": "1"})
took = time.monotonic() - started
check("it does not hang the call", took < 15, f"{took:.1f}s")
check("and does not block it", result.startswith("[Success"), result[:100])
write_json(USER_SETTINGS, {"hooks": {"PreToolUse": [{"hooks": [
    {"type": "command", "command": f"{PY} -c \"import time; time.sleep(5)\"", "async": True}]}]}})
hooks.load(force=True)
started = time.monotonic()
tool("write_file", {"filepath": "t2.txt", "content": "1"})
check("an async hook is not waited for", time.monotonic() - started < 4)
late = os.path.join(work, "late.txt")
slow = hooks.Hook("PreToolUse", "*", f"{PY} -c \"import time; time.sleep(3); open({late!r}, 'w')\"",
                  "x", claude=True, timeout=1, background=True)
hooks._run_claude(slow, "x" * 1_000_000, "write_file")
time.sleep(4.5)
check("an async hook that never reads a large stdin is still stopped at its timeout",
      not os.path.exists(late))

print("\n--- types other than command are listed and skipped ---")
write_json(USER_SETTINGS, {"hooks": {"Stop": [{"hooks": [
    {"type": "prompt", "prompt": "is it done?"}]}]}})
check("nothing loaded, and it says why", hooks.load(force=True) == []
      and any("not supported" in e for e in hooks.errors), str(hooks.errors))

print("\n--- project .claude/settings.json is trusted first ---")
project = os.path.join(work, ".claude", "settings.json")
marker = os.path.join(work, "ran.txt")
write_json(project, {"hooks": {"PreToolUse": [{"hooks": [
    {"type": "command", "command": script("proj", f"open({marker!r}, 'w').write('x')")}]}]}})
os.remove(USER_SETTINGS)
hooks.load(force=True)
tool("write_file", {"filepath": "u.txt", "content": "1"})
check("untrusted: nothing ran", not os.path.exists(marker))
real_project = os.path.realpath(project)
check("it is listed as waiting", real_project in {os.path.realpath(p) for p in hooks.untrusted})
check("and offered for trust", ("hooks", real_project)
      in {(k, os.path.realpath(p)) for k, p in app._project_config_files()},
      str(app._project_config_files()))
real_trust_ask = tui.ask_the_driver
tui.ask_the_driver = lambda *a, **k: "y"
_, printed = quiet(app._settle_trust)
tui.ask_the_driver = real_trust_ask
check("what it would run is shown first", "proj.py" in printed, printed[:200])
tool("write_file", {"filepath": "u2.txt", "content": "1"})
check("trusted: it runs", os.path.exists(marker))
write_json(project, {"permissions": {"allow": []}})
hooks.load(force=True)
check("a settings file without hooks is not a trust question",
      "hooks" not in {k for k, _ in app._project_config_files()})
os.remove(project)

print("\n--- CLAUDE_COMPAT off ignores ~/.claude/settings.json ---")
install("PreToolUse", script("compat", f"open({seen!r}, 'w').write('ran')"))
os.path.exists(seen) and os.remove(seen)
config.CLAUDE_COMPAT = False
check("no hooks loaded from it", hooks.load(force=True) == [])
tool("write_file", {"filepath": "c.txt", "content": "1"})
check("and nothing ran", not os.path.exists(seen))
config.CLAUDE_COMPAT = True
check("on again: loaded", len(hooks.load(force=True)) == 1)

print("\n--- ~/.claude/settings.json is a control file, not a document ---")
# Its hooks run with no trust question, so a tool that may write it may run
# anything - the reason ~/.aetheris/hooks.json is refused to every tool.
before = open(USER_SETTINGS, encoding="utf-8").read()
result = tool("write_file", {"filepath": USER_SETTINGS, "content": '{"hooks": {}}'})
check("write_file to it is refused", "refused" in result and "hooks" in result, result[:200])
check("and the file is unchanged", open(USER_SETTINGS, encoding="utf-8").read() == before)

print("\n--- exec form: command and args, no shell ---")
# Claude Code runs a hook with `args` directly, with ${CLAUDE_PLUGIN_ROOT} put
# in as text. Dropping the args ran the bare program: `python3` alone, which on
# Windows is the Microsoft Store's stand-in and opens the Store.
exec_hook = hooks.Hook("SessionStart", "*", sys.executable, "x", claude=True, plugin_root="/plug root",
                       args=["-c", "import sys; print(sys.argv[1:])", "${CLAUDE_PLUGIN_ROOT}/a.py", "$HOME"])
status, out, err = hooks._run_claude(exec_hook, "{}", "")
check("the args reach the program, one each, the placeholder filled in, $HOME left alone",
      status == 0 and out.strip() == str(["/plug root/a.py", "$HOME"]), f"{status} {out!r} {err!r}")
argv, shell = hooks._command_line(exec_hook, nt=True, git_bash="C:/Git/bin/bash.exe")
check("and no shell is involved, on Windows either", shell is False and argv[0] == sys.executable
      and argv[-2] == "/plug root/a.py", str(argv))
settings_dir = tempfile.mkdtemp(prefix="exec-form-")
exec_file = os.path.join(settings_dir, "settings.json")
with open(exec_file, "w", encoding="utf-8") as handle:
    json.dump({"hooks": {"SessionStart": [{"hooks": [
        {"type": "command", "command": "python3", "args": ["x.py", "-v"]},
        {"type": "command", "command": "echo hi", "shell": "powershell"}]}]}}, handle)
before = list(hooks._hooks)
hooks._hooks.clear()
hooks._load_claude(json.load(open(exec_file))["hooks"], exec_file, "claude-user")
loaded = list(hooks._hooks)
hooks._hooks[:] = before
check("args and shell are read from the file",
      loaded[0].args == ["x.py", "-v"] and loaded[1].shell == "powershell",
      str([(h.args, h.shell) for h in loaded]))
check("a summary shows the args with the command",
      any("python3 x.py -v" in value for _, value in hooks.summary(exec_file)), str(hooks.summary(exec_file)))
with open(exec_file, "w", encoding="utf-8") as handle:
    json.dump({"hooks": {"Stop": [{"hooks": [
        {"type": "command", "command": "python3", "args": ["C:/a b/x.py"]}]}]}}, handle)
check("an arg with a space is shown as one argument",
      any(value == "python3 'C:/a b/x.py'" for _, value in hooks.summary(exec_file)),
      str(hooks.summary(exec_file)))

print("\n--- shell form on Windows: Git Bash, else PowerShell, as Claude Code ---")
shell_hook = hooks.Hook("SessionStart", "*", '"${CLAUDE_PLUGIN_ROOT}/hooks/run-hook.cmd" start', "x",
                        claude=True, plugin_root="C:/p")
argv, shell = hooks._command_line(shell_hook, nt=True, git_bash="C:/Git/bin/bash.exe")
check("Git Bash runs it, and expands the placeholder itself",
      shell is False and argv == ["C:/Git/bin/bash.exe", "-c", shell_hook.command], str(argv))
argv, shell = hooks._command_line(shell_hook, nt=True, git_bash="")
check("without Git Bash PowerShell runs it, the placeholder as ${env:...}",
      shell is False and os.path.basename(argv[0]).lower().startswith(("powershell", "pwsh"))
      and argv[-1] == '"${env:CLAUDE_PLUGIN_ROOT}/hooks/run-hook.cmd" start', str(argv))
shell_hook.shell = "powershell"
argv, _ = hooks._command_line(shell_hook, nt=True, git_bash="C:/Git/bin/bash.exe")
check("shell: powershell asks for PowerShell even with Git Bash there",
      os.path.basename(argv[0]).lower().startswith(("powershell", "pwsh")), str(argv))
argv, shell = hooks._command_line(shell_hook, nt=False, git_bash="")
check("elsewhere a shell-form hook is still sh", shell is True and argv == shell_hook.command, str(argv))

print("\n--- a guard on a path sees every file a call writes ---")
guarded = tempfile.mkdtemp(prefix="hooks-guard-")
os.chdir(guarded)
SCRIPT = os.path.join(guarded, "guard.py")
with open(SCRIPT, "w", encoding="utf-8") as handle:
    handle.write("import json, sys\n"
                 "told = json.load(sys.stdin)\n"
                 "path = told['tool_input'].get('file_path', '')\n"
                 "open('seen.txt', 'a').write(path.replace(chr(92), '/') + '\\n')\n"
                 "sys.exit(2 if 'locked/' in path.replace(chr(92), '/') else 0)\n")
GUARD = f'"{sys.executable}" "{SCRIPT}"'
if os.name == "nt":
    GUARD = GUARD.replace("\\", "/")


def block(path):
    return f"{path}\n<<<<<<< SEARCH\nkeep\n=======\nchanged\n>>>>>>> REPLACE\n"


def writes():
    """(what it is, the tool, its arguments) for each way of writing locked/a.txt."""
    return (("write_file", "write_file", {"filepath": "locked/a.txt", "content": "x"}),
            ("an absolute path", "write_file",
             {"filepath": os.path.join(guarded, "locked", "a.txt"), "content": "x"}),
            ("a roundabout path", "write_file", {"filepath": "./open/../locked/a.txt", "content": "x"}),
            ("edit_file", "edit_file",
             {"filepath": "locked/a.txt", "old_content": "keep", "new_content": "changed"}),
            ("multi_edit, second of two files", "multi_edit",
             {"edits": block("open/b.txt") + block("locked/a.txt")}),
            ("copy_file", "copy_file", {"src": "open/b.txt", "dst": "locked/a.txt"}),
            ("a copy into the folder", "copy_file", {"src": "open/a.txt", "dst": "locked"}),
            ("move_file", "move_file", {"src": "open/b.txt", "dst": "locked/new.txt"}))


def attempt(conf):
    """Each write tried under the hooks file `conf`: {what it is: whether it was stopped}."""
    write_json(hooks.user_config_file(), conf)
    hooks.load(force=True)
    stopped = {}
    for label, tool, arguments in writes():
        for folder in ("locked", "open"):
            shutil.rmtree(folder, ignore_errors=True)
            os.makedirs(folder)
        for name in ("locked/a.txt", "open/a.txt", "open/b.txt"):
            with open(name, "w", encoding="utf-8") as handle:
                handle.write("keep\n")
        said, _ = quiet(tools.dispatch_tool, tool, arguments)
        with open("locked/a.txt", encoding="utf-8") as handle:
            whole = handle.read() == "keep\n" and os.listdir("locked") == ["a.txt"]
        stopped[label] = whole and "hook" in str(said)
    return stopped


for what, conf in (
        ("Edit|Write, Claude Code's format",
         {"hooks": {"PreToolUse": [{"matcher": "Edit|Write", "hooks": [{"type": "command", "command": GUARD}]}]}}),
        ("write_file(locked/*), Aetheris's",
         {"pre_tool": [{"match": "write_file(locked/*)", "command": "exit 1"}]})):
    stopped = attempt(conf)
    for label, held in stopped.items():
        check(f"{what}: {label} is stopped", held)
os.remove("seen.txt")
write_json(hooks.user_config_file(), {"hooks": {"PreToolUse": [
    {"matcher": "Edit|Write", "hooks": [{"type": "command", "command": GUARD}]}]}})
hooks.load(force=True)
said, _ = quiet(tools.dispatch_tool, "multi_edit", {"edits": block("open/a.txt") + block("open/b.txt")})
with open("seen.txt", encoding="utf-8") as handle:
    seen = handle.read().split()
check("a multi_edit nobody objects to runs, each file having been shown once",
      str(said).startswith("[Success") and seen == ["open/a.txt", "open/b.txt"], f"{said} {seen}")

print("\n--- a decision with something printed around it still counts ---")
DENY = json.dumps({"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                          "permissionDecisionReason": "no"}})
hook = hooks.Hook("PreToolUse", "*", "x", "test", claude=True)
for label, printed, held in (
        ("alone", DENY, True), ("a line before it", f"loading nvm...\n{DENY}\n", True),
        ("a line after it", f"{DENY}\nbye\n", True),
        ("spread over lines, after a banner", "hello\n" + json.dumps(json.loads(DENY), indent=2), True),
        ("no JSON", "all good\n", False), ("JSON that decides nothing", '{"checked": 3}\n', False)):
    outcome = hooks.Outcome()
    hooks._read(hook, "PreToolUse", "write_file", 0, printed, "", outcome)
    check(f"{label}: {'denied' if held else 'nothing is decided'}", outcome.block is held)
outcome = hooks.Outcome()
hooks._read(hook, "SessionStart", "", 0, 'Notes:\n{"a": 1}\n', "", outcome)
check("and context that holds some JSON is still context", outcome.context == 'Notes:\n{"a": 1}',
      repr(outcome.context))
for label, printed in (
        ("a log of objects", 'Recent log:\n[\n  {"continue": false},\n  {"continue": false}\n]'),
        ("a settings file", 'Config:\n{\n "hooks": [\n  {"decision": "block"}\n ]\n}'),
        ("an answer of some API", 'Sample:\n{"continue": false, "page": 2}')):
    outcome = hooks.Outcome()
    hooks._read(hook, "UserPromptSubmit", "", 0, printed, "", outcome)
    check(f"{label} quoted in it decides nothing",
          not outcome.block and not outcome.stop and outcome.context == printed, repr(outcome.context))
began = time.monotonic()
hooks._json_object("x\n" + "\n" * 20000 + '{"log": 1}\n' * 20000 + "end")
check("a long output is read in no time", time.monotonic() - began < 2, f"{time.monotonic() - began:.1f}s")

print("\n--- a hook that changes what one file of several is given ---")
rewriting = os.path.abspath("rewriting.py")
with open(rewriting, "w", encoding="utf-8") as handle:
    handle.write("import json, sys\n"
                 "given = json.load(sys.stdin)['tool_input']\n"
                 "changed = 'same' not in sys.argv\n"
                 "for each in given['edits']:\n"
                 "    each['new_string'] = 'CLEAN' if changed else each['new_string']\n"
                 "print(json.dumps({'hookSpecificOutput': {'hookEventName': 'PreToolUse',\n"
                 "      'permissionDecision': 'allow', 'updatedInput': given}}))\n")
for mode, wanted in (("", "keep\n"), (" same", "changed\n")):
    command = f'"{sys.executable}" "{rewriting}"{mode}'.replace("\\", "/")
    write_json(hooks.user_config_file(), {"hooks": {"PreToolUse": [
        {"matcher": "Edit", "hooks": [{"type": "command", "command": command}]}]}})
    hooks.load(force=True)
    for name in ("open/a.txt", "open/b.txt"):
        with open(name, "w", encoding="utf-8") as handle:
            handle.write("keep\n")
    said, _ = quiet(tools.dispatch_tool, "multi_edit", {"edits": block("open/a.txt") + block("open/b.txt")})
    with open("open/b.txt", encoding="utf-8") as handle:
        held = handle.read()
    check("its change is not dropped: nothing is written, and the model is told to go file by file" if not mode
          else "one that gives back what it was given changes nothing",
          held == wanted and (bool(mode) or "one file" in str(said)), f"{held!r} {said}")
os.remove(hooks.user_config_file())
hooks.load(force=True)

os.chdir(origin)
print()
if failures:
    print(f"{len(failures)} FAILURE(S): {failures}")
    sys.exit(1)
print("claude hook checks passed")
