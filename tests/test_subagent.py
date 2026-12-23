"""The sub-agent: what it may do, what it may not, and what comes back.

Driven by a scripted provider rather than a real model, so the checks are about
the harness's behaviour and not the model's mood. The one thing that matters
most is the last section: only the report crosses back, never the twenty tool
results the sub-agent waded through to write it.
"""
import atexit
import io
import json
import os
import re
import shutil
import sys
import tempfile
tempfile.tempdir = tempfile.mkdtemp(prefix="subagent-run-")  # every temp path below lands here
atexit.register(shutil.rmtree, tempfile.tempdir, ignore_errors=True)

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from aetheris import config
config.AUTO_ALLOW = True
config.MCP_ENABLED = False
config.SAVE_CHAT_HISTORY = False
config.SUBAGENT_MAX_TURNS = 4

from aetheris import providers
from aetheris import subagent
from aetheris import toolspec
from aetheris import tools

failures = []


def check(label, ok, extra=""):
    if not ok:
        failures.append(label)
    print(f"  [{'ok  ' if ok else 'FAIL'}] {label}{f'  {extra}' if extra else ''}")


class Scripted(providers.Provider):
    """Replays a fixed list of replies, and records what it was asked."""
    name = "scripted"
    label = "Scripted"
    needs_key = False

    def __init__(self, replies):
        super().__init__({"model": "scripted-1"})
        self.replies = list(replies)
        self.seen = []

    def ready(self):
        return ""

    async def stream(self, messages, max_tokens=None, tools=None):
        self.tools_seen = tools
        self.seen.append([dict(m) for m in messages])
        reply = self.replies.pop(0) if self.replies else "done."
        yield {"text": reply}
        yield {"done": True, "prompt_tokens": 1, "completion_tokens": 1,
               "total_seconds": 0.0, "eval_seconds": 0.0}


def with_provider(replies, fn):
    saved_state, saved_active = providers._state, providers._active
    scripted = Scripted(replies)
    providers._active = scripted
    quiet, real = io.StringIO(), sys.stdout
    sys.stdout = quiet
    try:
        return fn(), scripted, re.sub(r"\x1b\[[0-9;]*[A-Za-z]", "", quiet.getvalue())
    finally:
        sys.stdout = real
        providers._state, providers._active = saved_state, saved_active


work = tempfile.mkdtemp(prefix="subagent-")
open(os.path.join(work, "target.txt"), "w", encoding="utf-8").write("marker=zz-42\n")
os.chdir(work)

print("--- what it is offered ---")
offered = [t["name"] for t in json.loads(toolspec.prompt_schema(exclude=subagent.DENIED))]
check("it gets the ordinary tools", "read_file" in offered and "run_cmd" in offered)
for withheld in subagent.DENIED:
    check(f"it is not offered {withheld}", withheld not in offered)
check("over the text protocol it gets the raw-block rules",
      "<content>" in subagent.prompt(1, native=False))
check("over native tools it does not",
      "<content>" not in subagent.prompt(1, native=True))
check("either way it gets the behaviour rules",
      all("#### DO NOT" in subagent.prompt(1, native=n) for n in (True, False)))
check("and the tool list only when there is no tool interface",
      "AVAILABLE TOOLS" in subagent.prompt(1, native=False)
      and "AVAILABLE TOOLS" not in subagent.prompt(1, native=True))
check("its prompt says it cannot reach the user",
      "never will" in subagent.prompt(1))

print("\n--- a run that uses a tool and reports back ---")
script = [
    '<tool_call>\n{"name": "read_file", "arguments": {"filepath": "target.txt"}}\n</tool_call>',
    "The marker is zz-42, on line 1 of target.txt.",
]
report, scripted, printed = with_provider(script, lambda: subagent.run("find the marker"))
check("the report comes back", "zz-42" in report, repr(report[:60]))
check("only the report comes back", "[Tool Result" not in report)
check("it really called the tool", len(scripted.seen) == 2, f"{len(scripted.seen)} turns")
check("the tool result stayed in the sub-agent's own history",
      any("[Tool Result for 'read_file']" in m["content"]
          for m in scripted.seen[-1]), "")
check("the boundary is marked on screen",
      "sub-agent hired" in printed and "sub-agent reported back" in printed)

print("\n--- it cannot use what it was not offered ---")
script = [
    '<tool_call>\n{"name": "get_user_input", "arguments": {"questions": []}}\n</tool_call>',
    "I could not ask, so I assumed the default.",
]
report, scripted, _ = with_provider(script, lambda: subagent.run("ask the user"))
refusal = [m["content"] for m in scripted.seen[-1] if "[Tool Result" in m["content"]]
check("the call is refused, not run", refusal and "not available to a sub-agent" in refusal[0],
      str(refusal)[:80])
check("and it is told to carry on", "sub-agent" in report or "assumed" in report,
      repr(report[:60]))

# ...and what it *was* offered, it may use. `withheld(depth)` exists so that the
# listing, the schemas and the refusal cannot disagree, and the refusal in the
# loop was the one of the three still reading the raw `DENIED` tuple. With
# SUBAGENT_MAX_DEPTH raised above 1 - an ordinary `/set` - a depth-1 sub-agent
# was handed `spawn_agent` in its prompt and in its schemas and then refused it
# here, so it spent its budget on a tool it had been told it had.
config.SUBAGENT_MAX_DEPTH = 2
try:
    check("with depth to spare, spawn_agent is offered",
          "spawn_agent" not in subagent.withheld(1)
          and "spawn_agent" in subagent.prompt(1, native=False),
          str(subagent.withheld(1)))
    script = [
        '<tool_call>\n{"name": "spawn_agent", "arguments": {"task": "count to one"}}\n</tool_call>',
        "My own sub-agent answered.",
    ]
    _report, scripted, _ = with_provider(script + ["done"],
                                         lambda: subagent.run("delegate again"))
    results = [m["content"] for m in scripted.seen[-1] if "[Tool Result" in m["content"]]
    check("it is not then refused by the loop that offered it",
          results and "not available to a sub-agent" not in results[0],
          str(results)[:90])
finally:
    config.SUBAGENT_MAX_DEPTH = 1
check("and at the depth limit it is withheld again",
      "spawn_agent" in subagent.withheld(1), str(subagent.withheld(1)))

print("\n--- it cannot run forever ---")
loop = ['<tool_call>\n{"name": "git_status", "arguments": {}}\n</tool_call>'] * 8
report, scripted, _ = with_provider(loop + ["Ran out of turns; here is what I have."],
                                    lambda: subagent.run("loop forever"))
check("the turn budget stops it",
      len(scripted.seen) <= config.SUBAGENT_MAX_TURNS + 1,
      f"{len(scripted.seen)} turns for a budget of {config.SUBAGENT_MAX_TURNS}")
check("it is asked for a report rather than cut off",
      any("all 4 of your turns" in m["content"] for m in scripted.seen[-1]))

print("\n--- a model that thinks and says nothing ---")
report, scripted, _ = with_provider(["", "Here is the report after being asked again."],
                                    lambda: subagent.run("say something"))
check("an empty reply is nudged, not accepted",
      "after being asked again" in report, repr(report[:60]))
check("the nudge explains what happened",
      any("Your last reply was empty" in m["content"] for m in scripted.seen[-1]))
check("the empty turn is kept out of the history",
      not any(m["role"] == "assistant" and not m["content"].strip()
              for m in scripted.seen[-1]))

report, _, _ = with_provider(["", ""], lambda: subagent.run("say nothing at all"))
check("twice empty is reported, not returned as silence",
      "never wrote a report" in report, repr(report[:60]))

print("\n--- guards ---")
config.SUBAGENT_DEPTH = 1
check("a sub-agent may not hire one", "may not hire" in subagent.run("recurse"))
config.SUBAGENT_DEPTH = 0
check("an empty brief is refused", "needs a 'task'" in subagent.run("   "))
check("the depth counter is left where it was", config.SUBAGENT_DEPTH == 0)

print("\n--- the assistant's own tool call reaches it ---")
script = ["Nothing to do."]
saved_state, saved_active = providers._state, providers._active
providers._active = Scripted(script)
quiet, real = io.StringIO(), sys.stdout
sys.stdout = quiet
try:
    routed = tools.dispatch_tool("spawn_agent", {"task": "say nothing"})
finally:
    sys.stdout = real
    providers._state, providers._active = saved_state, saved_active
check("spawn_agent dispatches to the sub-agent", routed.strip() == "Nothing to do.",
      repr(routed[:50]))
check("spawn_agent is in the registry", toolspec.get("spawn_agent") is not None)
check("and has a handler", "spawn_agent" in tools._handlers())

print("\n--- a sub-agent's model is its own ---")
saved_state, saved_active = providers._state, providers._active
main = providers.OllamaProvider({"model": "main-m"})
providers._active = main
try:
    own = providers.for_agent("other-m")
    check("it runs on the model it was given", own.model == "other-m", own.model)
    check("and the session's provider and model do not move",
          providers.current() is main and main.model == "main-m"
          and main.settings == {"model": "main-m"})
    check("no model means the session's own provider", providers.for_agent("") is main)
finally:
    providers._state, providers._active = saved_state, saved_active


import asyncio
import threading
from aetheris import background, llm_client


class Together(providers.Provider):
    """The main loop hires two sub-agents in one reply; each sub-agent waits for
    the other to have started before it answers, so a run one after the other
    breaks the barrier instead of passing."""
    name = "together"
    label = "Together"
    needs_key = False

    def __init__(self):
        super().__init__({"model": "together-1"})
        self.barrier = threading.Barrier(2, timeout=5)
        self.main_turns = 0
        self.depths = []

    def ready(self):
        return ""

    async def stream(self, messages, max_tokens=None, tools=None):
        if "You are a sub-agent" in messages[0]["content"]:
            self.depths.append(config.SUBAGENT_DEPTH)
            task = messages[1]["content"].split("### YOUR TASK\n")[1].split("\n")[0]
            try:
                await asyncio.to_thread(self.barrier.wait)
                reply = f"report {task}: together"
            except threading.BrokenBarrierError:
                reply = f"report {task}: one after the other"
        else:
            self.main_turns += 1
            reply = ('<tool_call>{"name": "spawn_agent", "arguments": {"task": "A"}}</tool_call>\n'
                     '<tool_call>{"name": "spawn_agent", "arguments": {"task": "B"}}</tool_call>'
                     if self.main_turns == 1 else "both reported.")
        yield {"text": reply}
        yield {"done": True, "prompt_tokens": 1, "completion_tokens": 1,
               "total_seconds": 0.0, "eval_seconds": 0.0}


print("\n--- sub-agents hired in one reply work at the same time ---")
saved_state, saved_active = providers._state, providers._active
both = Together()
providers._active = both
config.NATIVE_TOOLS = False
history = [{"role": "system", "content": "main"}, {"role": "user", "content": "go"}]
quiet, real = io.StringIO(), sys.stdout
sys.stdout = quiet
try:
    answer = asyncio.run(llm_client.chat_turn(history))
finally:
    sys.stdout = real
    providers._state, providers._active = saved_state, saved_active
results = [m["content"] for m in history if m["content"].startswith("[Tool Result for 'spawn_agent']")]
check("both ran at once", len(results) == 2 and all("together" in r for r in results), str(results)[:160])
check("and their reports come back in the order they were asked for",
      "report A" in results[0] and "report B" in results[1], str(results)[:160])
check("each ran as a sub-agent", both.depths == [1, 1], str(both.depths))
check("the turn goes on to its answer", answer.strip() == "both reported.", repr(answer))
check("and the main loop is back at depth 0, unquiet",
      config.SUBAGENT_DEPTH == 0 and not config.SUBAGENT_QUIET)


spawn = ("spawn_agent", {"task": "look"})
write = ("write_file", {"filepath": "a.py", "content": "x"})
check("sub-agents after another call in the reply are not run ahead of it",
      llm_client._hired_together([write, spawn, spawn]) == [],
      llm_client._hired_together([write, spawn, spawn]))
check("those at the start of the reply still run together, and one after a write waits",
      llm_client._hired_together([spawn, spawn, write, spawn]) == [0, 1],
      llm_client._hired_together([spawn, spawn, write, spawn]))


class Background(Scripted):
    """A sub-agent that tries a command, then reports what came back."""

    async def stream(self, messages, max_tokens=None, tools=None):
        self.seen.append([dict(m) for m in messages])
        self.during = (config.SUBAGENT_DEPTH, config.UNATTENDED, providers.current() is self)
        if len(self.seen) == 1:
            reply = '<tool_call>{"name": "run_cmd", "arguments": {"command": "echo hi"}}</tool_call>'
        else:
            reply = "background report."
        yield {"text": reply}
        yield {"done": True, "prompt_tokens": 1, "completion_tokens": 1,
               "total_seconds": 0.0, "eval_seconds": 0.0}


print("\n--- a sub-agent in the background ---")
saved_state, saved_active = providers._state, providers._active
bg = Background([])
providers._active = bg
config.AUTO_ALLOW = False
quiet, real = io.StringIO(), sys.stdout
sys.stdout = quiet
try:
    started = subagent.run("look around", background=True)
    job_id = re.search(r"job (b\d+)", started).group(1)
    job = background.get(job_id)
    check("it returns at once with a job id", job is not None and "background as job" in started,
          started[:90])
    check("the conversation stays itself meanwhile",
          config.SUBAGENT_DEPTH == 0 and not config.UNATTENDED)
    job.wait(10)
    ended = background.take_finished()
finally:
    sys.stdout = real
    config.AUTO_ALLOW = True
    providers._state, providers._active = saved_state, saved_active
check("it ends with its report, handed out once", [j.id for j in ended] == [job_id]
      and "background report." in background.note(ended), background.note(ended)[:120])
check("it ran as an unattended sub-agent on its own provider", bg.during == (1, True, True),
      str(bg.during))
refused = [m["content"] for m in bg.seen[1] if "[Tool Result for 'run_cmd']" in m["content"]]
check("and a call that needs approval was refused, saying why",
      refused and "nobody can be asked" in refused[0], str(refused)[:160])
check("nothing it did was drawn", "echo hi" not in quiet.getvalue(), quiet.getvalue()[-200:])
check("a worktree job is not sent to the background",
      "cannot run in the background" in subagent.run("x", isolation="worktree", background=True))

print("\n--- Ctrl+C while a sub-agent's command runs ---")
import signal
import threading
import time
from aetheris import shell_session

waits, real_join = [], threading.Thread.join
threading.Thread.join = lambda self, timeout=None: waits.append(timeout) or real_join(self, timeout)
try:
    with_provider(["report"], lambda: subagent._run_off_thread("x", "", 1, providers.current()))
finally:
    threading.Thread.join = real_join
check("the wait for it is in steps: a wait without end cannot be interrupted on Windows",
      waits and None not in waits, str(waits[:3]))

if os.name == "nt":
    print("  [skip] a signal sent to this process, POSIX only")
else:
    config.AUTO_ALLOW = True
    began = []
    real_start = shell_session.start

    def noted(*arguments, **options):
        began.append(real_start(*arguments, **options))
        return began[-1]
    shell_session.start = noted

    def press():
        """Ctrl+C, as soon as the command is running."""
        while not began:
            time.sleep(0.02)
        time.sleep(0.2)
        os.kill(os.getpid(), signal.SIGINT)
    threading.Thread(target=press, daemon=True).start()
    one = '<tool_call>{"name": "run_cmd", "arguments": {"command": "sleep %d"}}</tool_call>'
    calls = [one % 300 + "\n" + one % 301] * 3
    was = signal.signal(signal.SIGINT, signal.default_int_handler)
    stopped = False
    try:
        with_provider(calls, lambda: subagent._run_off_thread("x", "", 1, providers.current()))
    except KeyboardInterrupt:
        stopped = True
    finally:
        signal.signal(signal.SIGINT, was)
        shell_session.start = real_start
    time.sleep(1.0)
    check("the wait ends at once", stopped)
    check("the command it was running is stopped", len(began) >= 1 and not began[0].alive)
    check("and it starts no other", len(began) == 1, str(len(began)))

print("\n--- Ctrl+C while a sub-agent asks for an approval ---")
if os.name == "nt":
    print("  [skip] a pseudo-terminal, POSIX only")
else:
    import contextvars
    import pty
    import select
    import termios
    import types
    from aetheris import tui
    keyboard, theirs = pty.openpty()
    real_stdin, sys.stdin = sys.stdin, open(theirs, encoding="utf-8", closefd=False)
    config.AUTO_ALLOW = False
    was = signal.signal(signal.SIGINT, signal.default_int_handler)

    def modes():
        """What a question changes; macOS adds a flag of its own when a mode goes back."""
        return termios.tcgetattr(theirs)[3] & (termios.ICANON | termios.ECHO | termios.IEXTEN)
    usual = modes()
    marker = os.path.join(tempfile.mkdtemp(prefix="subagent-orphan-"), "ran")
    try:
        for label, folded in (("a short question", None), ("a folded box", types.SimpleNamespace(mouse=True))):
            cancel, said = threading.Event(), {}

            def ask():
                subagent.CANCEL.set(cancel)
                with tui._ASKING:
                    said["asking"] = True
                    said["answer"] = tui.ask_the_driver("?", [], [("y", "Yes"), ("n", "No")], "? ", fold=folded)
            asking = threading.Thread(target=contextvars.copy_context().run, args=(ask,), daemon=True)
            asking.start()
            while "asking" not in said:
                time.sleep(0.02)
            time.sleep(0.3)
            cancel.set()
            tui.wait_for_question()
            asking.join(0.5)
            check(f"{label}: given up on, it stops reading and is a no",
                  not asking.is_alive() and said.get("answer", "") is None, str(said))
            check("the terminal is as it was", modes() == usual)
            os.write(keyboard, b"y\n")
            check("and what is typed next is left to whoever asks next",
                  bool(select.select([theirs], [], [], 1)[0]) and os.read(theirs, 10) == b"y\n")

        def press():
            time.sleep(1.0)
            os.kill(os.getpid(), signal.SIGINT)
        threading.Thread(target=press, daemon=True).start()
        call = '<tool_call>{"name": "run_cmd", "arguments": {"command": "touch %s"}}</tool_call>' % marker
        stopped = False
        try:
            with_provider([call] * 3, lambda: subagent._run_off_thread("x", "", 1, providers.current()))
        except KeyboardInterrupt:
            stopped = True
        for _ in range(3):
            os.write(keyboard, b"y\n")
            time.sleep(0.3)
        check("a yes typed after Ctrl+C runs nothing", stopped and not os.path.exists(marker))
    finally:
        signal.signal(signal.SIGINT, was)
        sys.stdin = real_stdin
        config.AUTO_ALLOW = True

print("\n--- a sub-agent that hired one of its own is stopped with it ---")
from aetheris import background
inner, real_work = {}, subagent._work


async def nested(task, context, depth, persona="", allowed=None, cancel=None):
    if depth == 1:
        return subagent._run_off_thread("inner", "", 2, None)
    inner["cancel"] = cancel
    while not cancel.is_set() and time.time() < inner["until"]:
        time.sleep(0.02)
    return "done"


subagent._work, inner["until"] = nested, time.time() + 10
job = background.AgentJob("outer")
try:
    ctx, work, _ = subagent._in_own_context(1, None, job.cancel, "", None, "outer", "", background=True)
    running = threading.Thread(target=ctx.run, args=(work,), daemon=True)
    running.start()
    while "cancel" not in inner and time.time() < inner["until"]:
        time.sleep(0.02)
    job.kill()
    check("the inner one is told to stop as well", "cancel" in inner and inner["cancel"].wait(2))
    inner["until"] = 0
    running.join(5)
finally:
    subagent._work = real_work

os.chdir(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
print()
if failures:
    print(f"{len(failures)} FAILURE(S): {failures}")
    sys.exit(1)
print("sub-agent checks passed")
