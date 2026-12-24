"""`/loop`, `/schedule`, `/tasks`, and the prompt they type into.

What is checked: an interval and a time are read the way a person writes them
and refused when they are not one; a one-off runs once and a loop runs on,
moved on from when it ran rather than catching up; a task is typed into an
open prompt only when the prompt is empty, ahead of nothing a person typed;
a background command that ended is passed on the same way, first; and the
commands list, create and stop what they say.
"""
import asyncio
import atexit
import contextlib
import datetime
import io
import os
import shutil
import sys
import tempfile
import time
tempfile.tempdir = tempfile.mkdtemp(prefix="tasks-run-")  # every temp path below lands here
atexit.register(shutil.rmtree, tempfile.tempdir, ignore_errors=True)

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ["AETHERIS_HOME"] = tempfile.mkdtemp(prefix="tasks-home-")

from aetheris import config          # noqa: E402
config.MCP_ENABLED = False
config.CHANNEL_ENABLED = False
config.GIT_AUTO_COMMIT = False
config.SAVE_CHAT_HISTORY = False
config.AUTO_ALLOW = True

from aetheris import app, background, scheduler, tools   # noqa: E402

failures = []


def check(label, ok, extra=""):
    if not ok:
        failures.append(label)
    print(f"  [{'ok  ' if ok else 'FAIL'}] {label}{f'  {extra}' if extra else ''}")


def py(code: str) -> str:
    """A command that runs `code` - Python rather than sh, so it reads the same
    to cmd on the Windows runner. `code` must not contain a double quote."""
    return f'"{sys.executable}" -c "{code}"'


SLEEP = py("import time; time.sleep(30)")


def quietly(fn, *args, **kwargs):
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        result = fn(*args, **kwargs)
    return result, out.getvalue()


print("--- an interval is read as it is written ---")
check("5m", scheduler.split_interval("5m check the CI") == (300.0, "check the CI"))
check("two words", scheduler.split_interval("2 hours run it") == (7200.0, "run it"))
check("compound", scheduler.split_interval("1h30m go") == (5400.0, "go"))
check("seconds", scheduler.parse_interval("90s") == 90.0)
check("a bare number is not one", scheduler.split_interval("10 things") == (0.0, "10 things"))
check("nor a word", scheduler.parse_interval("soon") == 0.0)
check("nor a made-up unit", scheduler.parse_interval("5x") == 0.0)

print("\n--- so is a time ---")
now = datetime.datetime(2026, 11, 20, 12, 0).timestamp()
due, rest = scheduler.split_when("in 20m deploy it", now)
check("in 20m", due == now + 1200 and rest == "deploy it", f"{due - now} {rest!r}")
due, rest = scheduler.split_when("20m deploy it", now)
check("20m on its own", due == now + 1200 and rest == "deploy it")
due, rest = scheduler.split_when("at 14:30 go", now)
check("at 14:30 is today, later",
      datetime.datetime.fromtimestamp(due) == datetime.datetime(2026, 11, 20, 14, 30)
      and rest == "go")
due, _ = scheduler.split_when("09:00 go", now)
check("a time already past is tomorrow's",
      datetime.datetime.fromtimestamp(due) == datetime.datetime(2026, 11, 21, 9, 0))
due, rest = scheduler.split_when("2026-12-01 08:15 release", now)
check("a date and a time",
      datetime.datetime.fromtimestamp(due) == datetime.datetime(2026, 12, 1, 8, 15)
      and rest == "release")
due, why = scheduler.split_when("2026-11-19 08:15 release", now)
check("a date and a time already past are refused, not run at once",
      due == 0 and "already passed" in why, why)
due, why = scheduler.split_when("tomorrow go", now)
check("anything else is refused, with what to type instead",
      due == 0 and "in 20m" in why, why)
due, why = scheduler.split_when("at 25:00 go", now)
check("and so is an hour that does not exist", due == 0 and "25:00" in why, why)

print("\n--- what falls due, and what it leaves behind ---")
scheduler.clear()
once = scheduler.add_once(now + 60, "check the deploy")
loop = scheduler.add_loop(300, "look at the CI", now=now)
check("nothing is due before its time", scheduler.due(now + 59) is None)
first = scheduler.due(now + 61)
check("the one-off goes when it is due", first is once)
check("and only once", once.id not in [t.id for t in scheduler.tasks()])
late = now + 300 + 1000          # held up by a long turn
ran = scheduler.due(late)
check("a loop that was held up goes once", ran is loop and scheduler.due(late) is None)
check("and its next run is an interval from when it ran", loop.due == late + 300,
      f"{loop.due - late}")
check("a loop tighter than the floor is held to it",
      scheduler.add_loop(1, "x", now=now).every == scheduler.MIN_INTERVAL)
started = scheduler.add_loop(600, "now please", now=now, first_now=True)
check("/loop's first run is now", started.due == now)
check("cancel takes one by id", [t.id for t in scheduler.cancel(loop.id)] == [loop.id])
check("and all of them with 'all'", scheduler.cancel("all") and scheduler.tasks() == [])


class FakeBuffer:
    def __init__(self, text=""):
        self.text = text


class FakePromptApp:
    def __init__(self, text=""):
        self.is_running = True
        self.current_buffer = FakeBuffer(text)
        self.result = None

    def exit(self, result=None):
        self.result = result
        self.is_running = False


class FakeSession:
    def __init__(self, text=""):
        self.app = FakePromptApp(text)


print("\n--- a due task is typed into an empty prompt, and only an empty one ---")
scheduler.clear()
task = scheduler.add_once(time.time() - 1, "/compact the parser work")
busy = FakeSession("half a sentence")
fired, _ = quietly(app._maybe_task_turn, busy)
check("a half-typed line is left alone", not fired and busy.app.result is None)
check("and the task waits for it", [t.id for t in scheduler.tasks()] == [task.id])
idle = FakeSession("")
app._auto_woke = False
fired, shown = quietly(app._maybe_task_turn, idle)
check("an empty prompt is closed with the task's line",
      fired and idle.app.result == "/compact the parser work", str(idle.app.result))
check("it says which task it was", task.id in shown, shown)
check("and the line is not counted as a person arriving", app._auto_woke is True)
app._auto_woke = False
check("nothing is due after it", not quietly(app._maybe_task_turn, FakeSession(""))[0])
closed = FakeSession("")
closed.app.is_running = False
scheduler.add_once(time.time() - 1, "later")
check("a prompt that is not open is not typed into",
      not quietly(app._maybe_task_turn, closed)[0])
scheduler.clear()

print("\n--- a background command that ended goes first ---")
started_text = tools.safe_run_cmd(py("print('bu' + 'ilt'); raise SystemExit(2)"), "", "true")
check("run_cmd with background returns a job id at once", "job b" in started_text,
      started_text)
job = background.jobs()[-1]
check("the job ends on its own", job.wait(10))
scheduler.add_once(time.time() - 1, "the scheduled one")
idle = FakeSession("")
fired, shown = quietly(app._maybe_task_turn, idle)
check("the ended job is what the prompt is closed with",
      fired and idle.app.result.startswith("[Background] Job " + job.id), str(idle.app.result))
# The command is spelled `'bu' + 'ilt'` so the output, not the command line quoted
# back, is what has to carry the word: a job that ended at once used to be
# collected before its output had arrived, and reported as printing nothing.
check("with its exit code and its output",
      "exit code 2" in idle.app.result and "\nbuilt" in idle.app.result,
      idle.app.result)
check("and it is said on screen", job.id in shown and "ended" in shown, shown)
idle = FakeSession("")
quietly(app._maybe_task_turn, idle)
check("the task goes next", idle.app.result == "the scheduled one", str(idle.app.result))
check("a turn started that way is not drawn back as typed",
      idle.app.result and app._NOT_TYPED[-1] == "[Background]")
config.BACKGROUND_WAKE = False
tools.safe_run_cmd(py("pass"), "", "true")
background.jobs()[-1].wait(10)
check("with BACKGROUND_WAKE off an ended job starts nothing",
      not quietly(app._maybe_task_turn, FakeSession(""))[0])
check("and is still there for the next turn to pass on",
      len(background.take_finished()) == 1)
config.BACKGROUND_WAKE = True
scheduler.clear()

print("\n--- the commands ---")


class Chat:
    messages = [{"role": "system", "content": "sys"}]
    session_id = None
    mcp_servers = []


def run(handler, line):
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        outcome = asyncio.run(handler(Chat(), line, line.lower()))
    return outcome, out.getvalue()


outcome, shown = run(app._cmd_loop, "/loop 5m check the CI and fix what fails")
loops = scheduler.tasks()
check("/loop makes a loop", len(loops) == 1 and loops[0].repeats
      and loops[0].prompt == "check the CI and fix what fails", shown)
check("which runs now, then every 5m", loops[0].due <= time.time() and loops[0].every == 300)
check("and is handled, not sent", outcome is app._HANDLED)
_, shown = run(app._cmd_loop, "/loop check it")
check("/loop without an interval says how", "Usage: /loop" in shown, shown)
_, shown = run(app._cmd_loop, "/loop 5m /loop 1m x")
check("a task cannot start another task", "cannot be what a task sends" in shown
      and len(scheduler.tasks()) == 1, shown)
_, shown = run(app._cmd_schedule, "/schedule in 20m check the deploy")
check("/schedule makes a one-off", any(not t.repeats and t.prompt == "check the deploy"
                                       for t in scheduler.tasks()), shown)
_, shown = run(app._cmd_schedule, "/schedule whenever check")
check("and refuses a time it cannot read", "not a time" in shown, shown)
long_job = tools.safe_run_cmd(SLEEP, "", "true")
job_id = background.running()[-1].id
_, shown = run(app._cmd_tasks, "/tasks")
check("/tasks lists loops, schedules and background commands",
      "l" in shown and "check the deploy" in shown and job_id in shown and "running" in shown,
      shown)
_, shown = run(app._cmd_tasks, f"/tasks stop {job_id}")
check("/tasks stop ends a background command", job_id in shown
      and not background.get(job_id).running, shown)
check("without telling the model it ended - it was stopped on purpose",
      job_id not in [j.id for j in background.take_finished()])
_, shown = run(app._cmd_tasks, "/tasks stop all")
check("/tasks stop all ends every task", scheduler.tasks() == [], shown)
_, shown = run(app._cmd_tasks, "/tasks stop nothing-here")
check("and says so when there is nothing by that name", "Nothing running" in shown, shown)

print("\n--- read_background and end_process ---")
tools.safe_run_cmd(py("import time; print('one', flush=True); time.sleep(0.3); print('two')"),
                   "", "true")
job = background.jobs()[-1]
job.wait(10)
first = tools.handle_read_background(job.id)
again = tools.handle_read_background(job.id)
check("read_background hands over what was printed", "one" in first and "two" in first, first)
check("and only what is new the next time", "Nothing new" in again, again)
check("a job read after it ended is not announced again",
      job.id not in [j.id for j in background.take_finished()])
check("an unknown job is named as unknown",
      tools.handle_read_background("b999").startswith("[Error]"))
listing = tools.handle_read_background("")
check("without an id it lists every job", job.id in listing and "Background jobs" in listing)
config.BACKGROUND_MAX_JOBS = 1
tools.safe_run_cmd(SLEEP, "", "true")
holder = background.running()[-1].id
refused = tools.safe_run_cmd(SLEEP, "", "true")
check("past BACKGROUND_MAX_JOBS a job is refused and the running ones named",
      refused.startswith("[Error] Not started") and f"{holder} (" in refused, refused)
stopped = tools.handle_end_process(background.running()[-1].id)
check("end_process stops a background job", "Stopped background job" in stopped, stopped)
config.BACKGROUND_MAX_JOBS = 4
check("a plain run_cmd still waits for its command",
      tools.safe_run_cmd(py("print('plain')"), "", "").strip() == "plain")

print("\n--- a job that ends mid-turn is passed on before the next request ---")
from aetheris import llm_client, providers   # noqa: E402


class Scripted(providers.Provider):
    name = "scripted"
    label = "Scripted"
    needs_key = False

    def __init__(self, replies):
        super().__init__({"model": "s-1"})
        self.replies = list(replies)
        self.seen = []

    def ready(self):
        return ""

    async def stream(self, messages, max_tokens=None, tools=None):
        self.seen.append([dict(m) for m in messages])
        yield {"text": self.replies.pop(0) if self.replies else "done."}
        yield {"done": True, "prompt_tokens": 1, "completion_tokens": 1,
               "total_seconds": 0.0, "eval_seconds": 0.0}


def call(arguments):
    import json
    return f'<tool_call>\n{json.dumps({"name": "run_cmd", "arguments": arguments})}\n</tool_call>'


scripted = Scripted([call({"command": py("print('fin' + 'ished')"), "background": "true"}),
                     call({"command": py("import time; time.sleep(1)")}),
                     "All done."])
saved_active, providers._active = providers._active, scripted
config.AUTO_VERIFY = False
history = [{"role": "system", "content": "sys"}, {"role": "user", "content": "build it"}]
try:
    with contextlib.redirect_stdout(io.StringIO()):
        asyncio.run(llm_client.chat_turn(history))
finally:
    providers._active = saved_active
last_request = scripted.seen[-1] if scripted.seen else []
told = [m["content"] for m in last_request if m["content"].startswith("[Background]")]
check("the third request carries the job's ending", len(told) == 1 and "\nfinished" in told[0],
      str(told))
check("and it is not handed out again", background.take_finished() == [])

print("\n--- a line sent while the turn runs reaches that turn ---")
from aetheris import tui   # noqa: E402


class Typing(Scripted):
    """The person types a line and presses Enter while the first reply streams."""

    async def stream(self, messages, max_tokens=None, tools=None):
        if not self.seen:
            tui._typed("use the other file\r", lambda: None)
        async for chunk in super().stream(messages, max_tokens, tools):
            yield chunk


tui.take_steered()
typing = Typing([call({"command": py("print('one')")}), "Switched."])
saved_active, providers._active = providers._active, typing
history = [{"role": "system", "content": "sys"}, {"role": "user", "content": "do it"}]
try:
    with contextlib.redirect_stdout(io.StringIO()):
        asyncio.run(llm_client.chat_turn(history))
finally:
    providers._active = saved_active
second = typing.seen[1] if len(typing.seen) > 1 else []
check("the next request ends with what was typed, as the person's message",
      second and second[-1] == {"role": "user", "content": "use the other file"},
      str(second[-1:]))
check("and it is not sent again", tui.take_steered() == [])

tui.steered[:] = ["and then the docs"]
idle = FakeSession("")
fired, shown = quietly(app._maybe_task_turn, idle)
check("one the turn ended before reading is sent as the next prompt",
      fired and idle.app.result == "and then the docs", str(idle.app.result))
check("saying so, and what was sent", "sending what you typed" in shown
      and "and then the docs" in shown, shown)
tui.steered[:] = ["wait"]
check("never over a half-typed line", not quietly(app._maybe_task_turn, FakeSession("half"))[0]
      and tui.steered == ["wait"])
tui.take_steered()

print("\n--- a queued ! or / line is its own prompt, never joined to the next ---")
tui.steered[:] = ["!git status", "thanks, carry on"]
first = FakeSession("")
quietly(app._maybe_task_turn, first)
check("the shell line goes alone", first.app.result == "!git status", repr(first.app.result))
second = FakeSession("")
quietly(app._maybe_task_turn, second)
check("and the line after it is the next prompt, not part of the command",
      second.app.result == "thanks, carry on", repr(second.app.result))
tui.steered[:] = ["look at a.py", "and b.py", "/compact"]
said = FakeSession("")
quietly(app._maybe_task_turn, said)
check("plain lines still go together, up to the command",
      said.app.result == "look at a.py\nand b.py" and tui.steered == ["/compact"],
      repr((said.app.result, tui.steered)))
tui.take_steered()


class TypingCommand(Typing):
    async def stream(self, messages, max_tokens=None, tools=None):
        if not self.seen:
            tui._typed("!ls\r", lambda: None)
        async for chunk in Scripted.stream(self, messages, max_tokens, tools):
            yield chunk


typing = TypingCommand([call({"command": py("print('one')")}), "Done."])
saved_active, providers._active = providers._active, typing
history = [{"role": "system", "content": "sys"}, {"role": "user", "content": "do it"}]
try:
    with contextlib.redirect_stdout(io.StringIO()):
        asyncio.run(llm_client.chat_turn(history))
finally:
    providers._active = saved_active
second = typing.seen[1] if len(typing.seen) > 1 else []
check("a ! line typed mid-turn is not handed to the model as text",
      not any(m.get("content") == "!ls" for m in second), str(second[-1:]))
check("it waits to run as the next prompt", tui.take_steered() == ["!ls"])

print("\n--- a command that ends at once keeps what it printed, every time ---")
lost = []
for n in range(25):
    tools.safe_run_cmd(py(f"print('mark{n}')"), "", "true")
    job = background.jobs()[-1]
    job.wait(10)
    if f"mark{n}" not in job.output():
        lost.append(n)
check("25 instant jobs, no output lost", not lost, str(lost))
background.take_finished()

print("\n--- a job's ending is redacted like a tool result ---")
# The notice is a message of its own, not a tool result, so the redaction that
# `run_cmd` and `read_background` get on the way out never saw it. The command
# reads the variable by name, so only the output can carry the value.
SECRET = "ghp_" + "notice0secret0value0123456789"
os.environ["GH_TOKEN"] = SECRET
try:
    tools.safe_run_cmd(py("import os; print(os.environ['GH_TOKEN'])"), "", "true")
    job = background.jobs()[-1]
    job.wait(10)
    check("the job did print the value", SECRET in job.output(), job.output()[:80])
    told = background.note(background.take_finished())
    check("the notice the model is given does not", SECRET not in told
          and "[hidden: $GH_TOKEN]" in told, told)
finally:
    del os.environ["GH_TOKEN"]

print("\n--- an @name in a job's output is not a mention ---")
with open("pulled.txt", "w", encoding="utf-8") as f:
    f.write("what is in the file")
background._jobs.clear()
tools.safe_run_cmd(py("print('see @pulled.txt')"), "", "true")
background.jobs()[-1].wait(10)
woken = FakeSession("")
quietly(app._maybe_task_turn, woken)


async def typed(line):
    """`line`, as it comes out of the prompt it was put into."""
    async def closed(*_):
        return line
    was, app._prompt = app._prompt, closed
    try:
        return await app._typed_or_remote(None, "> ")
    finally:
        app._prompt = was


line = config.safe_text(asyncio.run(typed(woken.app.result)))
(sent, _), _ = quietly(app._attach_mentions, line)
check("the job's ending is passed on as it is", "see @pulled.txt" in sent
      and "what is in the file" not in sent, sent)
line = config.safe_text(asyncio.run(typed("see @pulled.txt")))
(sent, _), _ = quietly(app._attach_mentions, line)
check("while the same words typed bring the file", "what is in the file" in sent, sent)
os.remove("pulled.txt")

print("\n--- a long call may move to the background: where, and with room ---")
import threading   # noqa: E402
check("the settings exist with their defaults",
      config.AUTO_BACKGROUND_SECONDS == 30 and config.MCP_BACKGROUND_TIMEOUT == 3600)
check("the main conversation's calls may move", background.movable())
config.SUBAGENT_DEPTH = 1
check("a sub-agent's calls may not", not background.movable())
config.SUBAGENT_DEPTH = 0
config.UNATTENDED = True
check("nor a turn nobody is watching", not background.movable())
config.UNATTENDED = False
seen = []
worker = threading.Thread(target=lambda: seen.append(background.movable()))
worker.start()
worker.join()
check("nor a call made from another thread", seen == [False])
check("there is room while fewer than BACKGROUND_MAX_JOBS run", background.room())
tools.safe_run_cmd(SLEEP, "", "true")
config.BACKGROUND_MAX_JOBS = len(background.running())
check("and none at the limit", not background.room())
config.BACKGROUND_MAX_JOBS = 4
background.stop(background.running()[-1].id)

print("\n--- run_or_move: a long in-process call becomes a job ---")
background.take_finished()          # what earlier sections left
config.AUTO_BACKGROUND_SECONDS = 1
quick = background.run_or_move("t", "t", lambda cancel: "fast", limit=10)
check("a quick call is just its result", quick == "fast")
gate = threading.Event()
said = background.run_or_move("mcp__s__slow", "s.slow",
                              lambda cancel: (gate.wait(5), "late")[1], limit=10)
job = background.running()[-1]
check("a slow call is moved and the model told so, word for word",
      said == background.moved_text("mcp__s__slow", job.id, False, 1)
      and said.startswith("[Background] 'mcp__s__slow' is still running and was moved to the "
                          f"background as job {job.id} (after 1s).")
      and f"read_background {job.id} shows progress; end_process {job.id} stops it." in said,
      said)
check("the job is named for the call", job.command == "s.slow")
gate.set()
job.wait(5)
check("its result is the job's end, handed out once",
      [j.output() for j in background.take_finished()] == ["late"]
      and background.take_finished() == [])
config.AUTO_BACKGROUND_SECONDS = 0
threading.Timer(0.1, background.MOVE.set).start()      # Ctrl+B, pressed while it waits
said = background.run_or_move("get_url", "u", lambda cancel: (time.sleep(0.5), "x")[1], limit=10)
check("the key moves it at once, and says by the user", "(by the user)" in said, said)
background.running()[-1].wait(5)
background.take_finished()
said = background.run_or_move("mcp__s__t", "t", lambda cancel: (cancel.wait(5), "stopped")[1],
                              limit=0.5)
check("with the automatic move off, the call's own limit still ends it",
      said == "[Error] 'mcp__s__t' timed out after 0.5s.", said)
config.AUTO_BACKGROUND_SECONDS = 1


def broken(cancel):
    raise ValueError("no such page")


check("a call that raises is an error result",
      background.run_or_move("get_url", "u", broken, limit=5).startswith("[Error]")
      and "no such page" in background.run_or_move("get_url", "u", broken, limit=5))
config.BACKGROUND_MAX_JOBS = len(background.running())
tools.safe_run_cmd(SLEEP, "", "true") if not background.running() else None
config.BACKGROUND_MAX_JOBS = max(1, len(background.running()))
full = background.run_or_move("t", "t", lambda cancel: (time.sleep(1.5), "waited")[1], limit=10)
check("with no room the call stays in the foreground and gives its own result",
      full == "waited", full)
config.BACKGROUND_MAX_JOBS = 4
for running_job in background.running():
    background.stop(running_job.id)
background.take_finished()
failed = background.run_or_move(
    "t", "t", lambda cancel: (time.sleep(1.5), "[Error] the server went away")[1], limit=10)
moved_job = background.jobs()[-1]
moved_job.wait(5)
check("a moved call that ends in an error is a failed job",
      "moved to the background" in failed and "failed" in moved_job.state()
      and "the server went away" in moved_job.output(), moved_job.state())
background.take_finished()
seen = []
for attempt in range(20):           # a call ending as it is moved: told once, never twice
    said = background.run_or_move("t", "t", lambda cancel: (time.sleep(0.98), "edge")[1],
                                  limit=10)
    if said != "edge":              # moved: count its end in this attempt, however late
        background.jobs()[-1].wait(5)
    ended = [j.output() for j in background.take_finished()]
    seen.append((said == "edge") + ended.count("edge"))
check("a call that ends just as it moves reaches the model exactly once",
      seen == [1] * 20, str(seen))
config.AUTO_BACKGROUND_SECONDS = 30

print("\n--- a long run_cmd hands its running session over ---")
from aetheris import shell_session   # noqa: E402
background.take_finished()
config.AUTO_BACKGROUND_SECONDS = 1
said = tools.safe_run_cmd(py("import time; print('first', flush=True); time.sleep(3); "
                             "print('second')"), "", "")
job = background.jobs()[-1]
check("a long command moves to the background",
      said.startswith("[Background] 'run_cmd' is still running") and job.id in said
      and "(after 1s)" in said, said)
job.wait(10)
check("the output from before the move and after it are both in the job",
      "first" in job.output() and "second" in job.output(), repr(job.output()))
check("its end is handed out once",
      [j.id for j in background.take_finished()] == [job.id] and background.take_finished() == [])
asked = tools.safe_run_cmd(py("x = input('name? '); print(x)"), "", "")
check("a command asking for input in time is still reported as waiting, not moved",
      "[Waiting]" in asked and "is still running and was moved" not in asked, asked)
for waiting_session in shell_session.active():
    waiting_session.close()
config.AUTO_BACKGROUND_SECONDS = 0
threading.Timer(0.3, background.MOVE.set).start()      # Ctrl+B, while it runs
said = tools.safe_run_cmd(py("import time; time.sleep(2)"), "", "")
check("Ctrl+B moves it at once, even with the automatic move off", "(by the user)" in said, said)
background.jobs()[-1].wait(5)
background.take_finished()
config.AUTO_BACKGROUND_SECONDS = 1
before = len(background.jobs())
mine = tools.run_user_cmd(py("import time; time.sleep(2); print('all mine')"))
check("the person's own !command is waited for, never moved",
      "all mine" in mine and len(background.jobs()) == before, mine)
config.AUTO_BACKGROUND_SECONDS = 30

print("\n--- web calls move too; the clock starts after approval ---")
from aetheris import netguard   # noqa: E402
import requests                 # noqa: E402


class Page:
    is_redirect, status_code, encoding, reason = False, 200, "utf-8", "OK"
    headers = {"Content-Type": "text/plain"}

    def raise_for_status(self):
        pass

    def iter_content(self, chunk_size=1):
        yield b"the page text"

    def close(self):
        pass


def slow_get(*args, **kwargs):
    time.sleep(2)
    return Page()


real_get, real_refusal = requests.get, netguard.refusal
real_prompt = tools._approval_prompt
requests.get, netguard.refusal = slow_get, (lambda url: "")
config.AUTO_BACKGROUND_SECONDS = 1
try:
    said = tools.handle_get_url("https://example.com/")
    job = background.jobs()[-1]
    check("a slow get_url moves to the background",
          said.startswith("[Background] 'get_url' is still running") and job.id in said, said)
    job.wait(10)
    check("and its job ends with the page", job.output() == "the page text", job.output())
    background.take_finished()
    requests.get = lambda *a, **k: Page()
    tools._approval_prompt = lambda *a, **k: (time.sleep(2), True)[1]
    long_url = "https://example.com/?" + "q" * (config.GET_URL_QUIET_CHARS + 1)
    check("time spent at the approval question does not count",
          tools.handle_get_url(long_url) == "the page text")
    requests.get = slow_get
    said = tools.handle_call_api("https://example.com/api", "GET")
    job = background.jobs()[-1]
    check("a slow call_api moves, though its question took longer than the threshold",
          "'call_api' is still running" in said, said)
    job.wait(10)
    check("and its job ends with the response",
          "[API Response]" in job.output() and "the page text" in job.output(), job.output())
    background.take_finished()
finally:
    requests.get, netguard.refusal = real_get, real_refusal
    tools._approval_prompt = real_prompt
    config.AUTO_BACKGROUND_SECONDS = 30
real_pipeline = tools.search_pipeline
tools.search_pipeline = lambda query: (time.sleep(2), "found it")[1]
config.AUTO_BACKGROUND_SECONDS = 1
try:
    said = tools.handle_search_web("slow query")
    job = background.jobs()[-1]
    check("a slow search_web moves too", "'search_web' is still running" in said, said)
    job.wait(10)
    check("and its job ends with what was found", job.output() == "found it")
    background.take_finished()
finally:
    tools.search_pipeline = real_pipeline
    config.AUTO_BACKGROUND_SECONDS = 30

print("\n--- Ctrl+C while a call waits; stopping one that cannot be interrupted ---")
import _thread   # noqa: E402
seen_cancel = threading.Event()


def until_cancelled(cancel):
    cancel.wait(10)
    seen_cancel.set()
    return "stopped"


threading.Timer(0.3, _thread.interrupt_main).start()
try:
    background.run_or_move("mcp__s__t", "t", until_cancelled, limit=60)
    interrupted = False
except KeyboardInterrupt:
    interrupted = True
check("Ctrl+C while it waits reaches the caller and cancels the call",
      interrupted and seen_cancel.wait(2))
background.take_finished()
config.AUTO_BACKGROUND_SECONDS = 1
release = threading.Event()
said = background.run_or_move("call_api", "GET x", lambda cancel: (release.wait(10), "sent")[1],
                              limit=None)
job = background.jobs()[-1]
began = time.time()
stopped = tools.handle_end_process(job.id)
check("a moved call that cannot be interrupted is let go of at once",
      not job.running and time.time() - began < 2 and "Stopped" in stopped,
      f"{job.state()} {stopped}")
check("and the job says its result is dropped", "dropped" in job.output(), job.output())
release.set()
time.sleep(0.3)
check("whatever it returns later is dropped, not announced",
      "sent" not in job.output() and background.take_finished() == [])
config.AUTO_BACKGROUND_SECONDS = 30

print("\n--- a moved call's result says where it went ---")
from aetheris import tui   # noqa: E402
out, real_out = io.StringIO(), sys.stdout
sys.stdout = out
try:
    tui._fmt_tool_result("get_url", background.moved_text("get_url", "b9", False, 30))
finally:
    sys.stdout = real_out
check("it ends 'running in background', not 'done'",
      "running in background (b9)" in out.getvalue() and "╰─ done" not in out.getvalue(),
      out.getvalue()[-120:])

print("\n--- get_url through r.jina.ai, when set ---")
asked = []


class Reply(Page):
    def __init__(self, body=b"the page text", status=200):
        self.body, self.status_code = body, status

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(f"{self.status_code}")

    def iter_content(self, chunk_size=1):
        yield self.body


def answering(*replies):
    replies = list(replies)

    def get(url, **kwargs):
        asked.append((url, dict(kwargs.get("headers") or {})))
        return replies.pop(0)
    return get


real_get, real_refusal = requests.get, netguard.refusal
netguard.refusal = lambda url: ""
os.environ.pop("JINA_API_KEY", None)
try:
    config.GET_URL_READER = "jina"
    requests.get = answering(Reply(b"# Title\n\nclean markdown"))
    said = tools.handle_get_url("https://example.com/")
    check("jina is asked for the page, as markdown",
          asked[-1][0] == "https://r.jina.ai/https://example.com/"
          and asked[-1][1].get("X-Respond-With") == "markdown"
          and "Authorization" not in asked[-1][1] and "clean markdown" in said, str(asked[-1]))
    os.environ["JINA_API_KEY"] = "jina-test-key"
    requests.get = answering(Reply(b"md"))
    tools.handle_get_url("https://example.com/")
    check("with JINA_API_KEY set it is sent as a bearer token",
          asked[-1][1].get("Authorization") == "Bearer jina-test-key")
    os.environ.pop("JINA_API_KEY")
    asked.clear()
    requests.get = answering(Reply(b"slow down", 429), Reply(b"the direct text"))
    said = tools.handle_get_url("https://example.com/")
    check("a refusal from jina falls back to fetching the page directly",
          [url for url, _ in asked] == ["https://r.jina.ai/https://example.com/",
                                        "https://example.com/"]
          and "the direct text" in said, f"{asked} {said}")
    asked.clear()
    requests.get = answering(Reply(b"   "), Reply(b"the direct text"))
    said = tools.handle_get_url("https://example.com/")
    check("so does an empty answer", "the direct text" in said, said)
    asked.clear()
    netguard.refusal = lambda url: "a private address"
    said = tools.handle_get_url("http://10.0.0.1/")
    check("an address get_url refuses is never handed to jina",
          asked == [] and said.startswith(config.TOOL_REFUSAL_PREFIX), said)
    netguard.refusal = lambda url: ""
    config.GET_URL_READER = "direct"
    requests.get = answering(Reply(b"the direct text"))
    tools.handle_get_url("https://example.com/")
    check("set to direct, jina is never asked", asked == [("https://example.com/", asked[-1][1])])
finally:
    requests.get, netguard.refusal = real_get, real_refusal
    config.GET_URL_READER = "direct"

background.shutdown()
print()
if failures:
    print(f"{len(failures)} FAILURE(S): {failures}")
    sys.exit(1)
print("task checks passed")
