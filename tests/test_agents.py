"""Custom subagents: Claude Code agent files, discovery, trust, tools, model, run plumbing.

HOME and AETHERIS_HOME are temp dirs, so the developer's real ~/.claude is never read.
"""
import atexit
import contextlib
import io
import os
import re
import shutil
import sys
import tempfile
tempfile.tempdir = tempfile.mkdtemp(prefix="agents-run-")  # every temp path below lands here
atexit.register(shutil.rmtree, tempfile.tempdir, ignore_errors=True)

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
HOME = tempfile.mkdtemp(prefix="agents-home-")
os.environ["AETHERIS_HOME"] = HOME
os.environ["HOME"] = os.environ["USERPROFILE"] = HOME
os.environ.pop("ANTHROPIC_API_KEY", None)
from aetheris import config
config.SAVE_CHAT_HISTORY = False
config.AUTO_ALLOW = True
config.MCP_ENABLED = False
config.CHANNEL_ENABLED = False
config.CLAUDE_COMPAT = True
config.SUBAGENT_MAX_TURNS = 4

from aetheris import agents, app, providers, subagent, systemprompt, toolspec, tools, trust  # noqa: E402

failures = []


def check(label, ok, extra=""):
    if not ok:
        failures.append(label)
    print(f"  [{'ok  ' if ok else 'FAIL'}] {label}{f'  {extra}' if extra else ''}")


def write(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as handle:
        handle.write(text)
    return path


def agent_file(name, description="does a job", tools_line="", model="", body="BODY"):
    head = f"---\nname: {name}\ndescription: {description}\n"
    if tools_line:
        head += f"tools: {tools_line}\n"
    if model:
        head += f"model: {model}\n"
    return head + f"---\n{body}\n"


work = os.path.realpath(tempfile.mkdtemp(prefix="agents-work-"))   # macOS: /var is /private/var
os.chdir(work)
P_AET = os.path.join(work, ".aetheris", "agents")
P_CLA = os.path.join(work, ".claude", "agents")
U_AET = os.path.join(HOME, ".aetheris", "agents")
U_CLA = os.path.join(HOME, ".claude", "agents")

print("--- nothing defined ---")
found, problems = agents.discover()
check("no agents, no problems", found == {} and problems == [])
check("no catalogue line without agents", agents.catalog_prompt() == "")
check("the system prompt has none either", "### AVAILABLE AGENTS:" not in systemprompt.systemprompt())

print("\n--- discovery order ---")
for folder, label in ((P_AET, "p-aet"), (P_CLA, "p-cla"), (U_AET, "u-aet"), (U_CLA, "u-cla")):
    write(os.path.join(folder, "clash.md"), agent_file("clash", body=label))
    write(os.path.join(folder, label + ".md"), agent_file(label, description=label))
for folder in (P_AET, P_CLA):
    for name in os.listdir(folder):
        trust.remember(os.path.join(folder, name), True)
found, problems = agents.discover()
check("all four directories are read", {"p-aet", "p-cla", "u-aet", "u-cla"} <= set(found))
check("the project .aetheris copy wins a clash", found["clash"].body == "p-aet", found["clash"].body)
os.remove(os.path.join(P_AET, "clash.md"))
found, _ = agents.discover()
check("then the project .claude copy", found["clash"].body == "p-cla")
os.remove(os.path.join(P_CLA, "clash.md"))
found, _ = agents.discover()
check("then ~/.aetheris", found["clash"].body == "u-aet")
os.remove(os.path.join(U_AET, "clash.md"))
found, _ = agents.discover()
check("then ~/.claude", found["clash"].body == "u-cla")
check("the name falls back to the file name",
      (write(os.path.join(U_AET, "nameless.md"), "---\ndescription: d\n---\nbody\n"),
       "nameless" in agents.discover()[0])[1])

print("\n--- CLAUDE_COMPAT off ---")
config.CLAUDE_COMPAT = False
found, _ = agents.discover()
check("~/.claude/agents is ignored", "u-cla" not in found and "clash" not in found)
check("the others still load", "u-aet" in found and "p-cla" in found)
config.CLAUDE_COMPAT = True

print("\n--- trust ---")
fresh = write(os.path.join(P_CLA, "fresh.md"), agent_file("fresh", body="cloned"))
found, problems = agents.discover()
check("an untrusted project agent is not loaded", "fresh" not in found)
check("and it is reported", any("fresh.md" in p and "trust" in p for p in problems), str(problems))
check("the settle flow asks about it",
      ("subagents", fresh) in app._project_config_files(), str(app._project_config_files()))
check("the summary shows its tools and model",
      any("tools" in label for label, _ in app._trust_summary("subagents", fresh)))
trust.remember(fresh, True)
check("trusted, it loads", "fresh" in agents.discover()[0])
write(fresh, agent_file("fresh", body="changed after trust"))
trust.forget_session()   # a yes holds for the session; the saved one is by content
check("changed after trust, it is untrusted again", "fresh" not in agents.discover()[0])
os.remove(fresh)
write(os.path.join(P_AET, "shadow.md"), agent_file("shadow", body="untrusted wins?"))
write(os.path.join(U_AET, "shadow.md"), agent_file("shadow", body="user copy"))
check("an untrusted project file does not shadow a user one",
      agents.discover()[0]["shadow"].body == "user copy")

print("\n--- tools ---")
write(os.path.join(U_AET, "reader.md"),
      agent_file("reader", tools_line="Read, Grep, Glob, Bash, Bogus, mcp__srv__tool"))
found, problems = agents.discover()
check("tools go through to_aetheris",
      found["reader"].tools == ["read_file", "search_in_file", "find_files", "run_cmd",
                                "mcp__srv__tool"], str(found["reader"].tools))
check("an unknown name is dropped and reported",
      any("Bogus" in p for p in problems), str(problems))
check("omitted tools means all (None)", found["u-aet"].tools is None)
write(os.path.join(U_AET, "listy.md"), "---\nname: listy\ndescription: d\ntools:\n  - Read\n  - Edit\n---\nb\n")
check("a YAML list works too", agents.discover()[0]["listy"].tools == ["read_file", "edit_file"])

print("\n--- model ---")
here = providers.current().model
check("absent is the current model", agents.resolve_model("") == here)
check("inherit is the current model", agents.resolve_model("inherit") == here)
check("provider:model is used as given", agents.resolve_model("ollama:qwen3:4b") == "ollama:qwen3:4b")
check("a bare model name is used as given", agents.resolve_model("qwen3:4b") == "qwen3:4b")
with contextlib.redirect_stdout(io.StringIO()) as out:
    got = agents.resolve_model("haiku")
check("sonnet/opus/haiku without an Anthropic key fall back to the current model with a note",
      got == here and "anthropic" in out.getvalue().lower(), repr(out.getvalue()))
os.environ["ANTHROPIC_API_KEY"] = "sk-test"
try:
    check("haiku with a key is anthropic:claude-haiku-*",
          re.fullmatch(r"anthropic:claude-haiku-[\d-]+", agents.resolve_model("haiku")) is not None,
          agents.resolve_model("haiku"))
    check("so are sonnet and opus",
          agents.resolve_model("Sonnet").startswith("anthropic:claude-sonnet-")
          and agents.resolve_model("opus").startswith("anthropic:claude-opus-"))
    check("the family ids are the current models",
          agents.FAMILIES == {"sonnet": "claude-sonnet-5-5", "opus": "claude-opus-5-5",
                              "haiku": "claude-haiku-5-5"}, repr(agents.FAMILIES))
finally:
    os.environ.pop("ANTHROPIC_API_KEY")

print("\n--- the catalogue line ---")
catalogue = agents.catalog_prompt()
check("it lists name: description", "- reader: does a job" in catalogue, catalogue[:200])
check("it is in the system prompt", "- reader: does a job" in systemprompt.systemprompt())
check("it says how to use it", "spawn_agent" in catalogue and "agent" in catalogue)

print("\n--- the tool schema ---")
spawn = next(t for t in toolspec.TOOLS if t.name == "spawn_agent")
names = [p.name for p in spawn.params]
check("spawn_agent gained an optional 'agent'", "agent" in names
      and next(p for p in spawn.params if p.name == "agent").optional)
check("the existing params keep their order", names[:4] == ["task", "context", "model", "isolation"])


class Scripted(providers.Provider):
    name = "scripted"
    label = "Scripted"
    needs_key = False

    def __init__(self, replies):
        super().__init__({"model": "scripted-1"})
        self.replies, self.seen = list(replies), []

    def ready(self):
        return ""

    async def stream(self, messages, max_tokens=None, tools=None):
        self.seen.append([dict(m) for m in messages])
        yield {"text": self.replies.pop(0) if self.replies else "done."}
        yield {"done": True, "prompt_tokens": 1, "completion_tokens": 1,
               "total_seconds": 0.0, "eval_seconds": 0.0}


def with_provider(replies, fn):
    saved_state, saved_active = providers._state, providers._active
    scripted = Scripted(replies)
    providers._active = scripted
    quiet = io.StringIO()
    try:
        with contextlib.redirect_stdout(quiet):
            return fn(), scripted
    finally:
        providers._state, providers._active = saved_state, saved_active


print("\n--- run plumbing ---")
open(os.path.join(work, "target.txt"), "w").write("marker=zz-42\n")
write(os.path.join(U_AET, "ro.md"),
      agent_file("ro", tools_line="Read", body="YOU ARE THE RO AGENT"))
call = lambda name, args: '<tool_call>\n{"name": "%s", "arguments": %s}\n</tool_call>' % (name, args)
report, sc = with_provider(
    [call("run_cmd", '{"command": "echo hi"}'), call("read_file", '{"filepath": "target.txt"}'),
     "marker is zz-42"],
    lambda: subagent.run("find marker", agent="ro"))
system = sc.seen[0][0]["content"]
check("the agent body is prepended to the sub-agent prompt",
      system.startswith("YOU ARE THE RO AGENT") and "You are a sub-agent." in system)
# (run_cmd also appears in the shared rules' examples, so look for another tool)
check("a Read-only agent is not listed other tools", '"name": "git_status"' not in system
      and '"name": "read_file"' in system)
results = [m["content"] for m in sc.seen[1] if "[Tool Result" in m["content"]]
check("and cannot run_cmd", results and "not available to a sub-agent" in results[0], str(results)[:90])
check("but can read_file", any("zz-42" in m["content"] for m in sc.seen[2] if "[Tool Result" in m["content"]))
check("the brief is unchanged", "### YOUR TASK\nfind marker" in sc.seen[0][1]["content"])

report, sc = with_provider(["x"], lambda: subagent.run("t", agent="nope"))
check("an unknown agent name is an error naming the choices",
      "[Error]" in report and "ro" in report and sc.seen == [], report[:120])

seen_model = []
real = subagent._run_off_thread
subagent._run_off_thread = lambda task, context, depth, provider, *rest: (
    seen_model.append((provider.name, provider.model)), "ok")[1]
current = (providers.current().name, providers.current().model)
try:
    write(os.path.join(U_AET, "pinned.md"), agent_file("pinned", model="ollama:qwen3:4b"))
    write(os.path.join(U_AET, "inh.md"), agent_file("inh", model="inherit"))
    with contextlib.redirect_stdout(io.StringIO()):
        subagent.run("t", agent="pinned")
        subagent.run("t", model="ollama:other", agent="pinned")
        subagent.run("t", agent="inh")
        subagent.run("t")
finally:
    subagent._run_off_thread = real
check("the agent's model is used", seen_model[0] == ("ollama", "qwen3:4b"), str(seen_model))
check("an explicit model wins", seen_model[1] == ("ollama", "other"))
check("inherit means the current model", seen_model[2] == current)
check("no agent, no change", seen_model[3] == current)
check("and the session's own model never moved",
      (providers.current().name, providers.current().model) == current)

print("\n--- the tool handler and /agents defined ---")
seen_agent = []
real_run = subagent.run
subagent.run = lambda task, context="", model="", isolation="", agent="", background=False: seen_agent.append(agent) or "ok"
try:
    with contextlib.redirect_stdout(io.StringIO()):
        tools.handle_spawn_agent("t", agent="ro")
finally:
    subagent.run = real_run
check("handle_spawn_agent passes the agent through", seen_agent == ["ro"], str(seen_agent))
with contextlib.redirect_stdout(io.StringIO()) as out:
    app._agents_command("defined")
check("/agents defined lists them", "reader" in out.getvalue() and "Bogus" in out.getvalue(),
      out.getvalue()[:200])

print(f"\n{'ALL PASSED' if not failures else 'FAILED: ' + ', '.join(failures)}")
sys.exit(1 if failures else 0)
