"""`aetheris -p`: one prompt in, one answer out, nothing drawn on stdout.

The point of a headless mode is that something other than a person reads the
output - a pipe, a CI job, a benchmark that runs the same request fifty times
and counts. So what is checked is the contract that reader depends on: stdout
is the answer alone or one JSON object, the JSON says which tools ran and how
each ended, the prompt can arrive on stdin, and a failure is an exit status and
an `error` field rather than a traceback in the middle of the output.
"""
import asyncio
import atexit
import contextlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
tempfile.tempdir = tempfile.mkdtemp(prefix="headless-run-")  # every temp path below lands here
atexit.register(shutil.rmtree, tempfile.tempdir, ignore_errors=True)

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
HOME = tempfile.mkdtemp(prefix="headless-home-")
os.environ["AETHERIS_HOME"] = HOME
# `-p` reads a piped stdin to its end, as it should - so the in-process runs
# below would read whatever this script was started with. CI closes it; a
# runner that leaves a pipe open made the suite wait for ever. Nothing is piped
# here unless a check says so.
sys.stdin = io.StringIO("")

from aetheris import config          # noqa: E402
config.MCP_ENABLED = False
config.SAVE_CHAT_HISTORY = False
config.GIT_AUTO_COMMIT = False
config.AUTO_VERIFY = False
config.CHANNEL_ENABLED = False

from aetheris import app, providers, tools   # noqa: E402

failures = []


def check(label, ok, extra=""):
    if not ok:
        failures.append(label)
    print(f"  [{'ok  ' if ok else 'FAIL'}] {label}{f'  {extra}' if extra else ''}")


print("--- the command line ---")
args = app._parse_args(["-p", "hello"])
check("-p takes the prompt", args.prompt == "hello" and not args.json_out)
args = app._parse_args(["-p"])
check("-p alone means the prompt comes from stdin", args.prompt == "")
args = app._parse_args(["--print", "x", "--json", "--auto-allow"])
check("--json and --auto-allow go with it", args.json_out and args.auto_allow)
check("and no -p is an interactive session", app._parse_args([]).prompt is None)
with contextlib.redirect_stderr(io.StringIO()):
    try:
        app._parse_args(["--json"])
        refused = False
    except SystemExit as stop:
        refused = stop.code == 2
check("--json without -p is a usage error, not ignored", refused)

print("\n--- where the prompt comes from ---")
piped = tempfile.NamedTemporaryFile("w+", suffix=".txt", delete=False, encoding="utf-8")
piped.write("line one\nline two\n")
piped.flush()
piped.seek(0)
check("a piped file is appended to the prompt",
      app._headless_prompt("explain this:", piped) == "explain this:\n\nline one\nline two",
      repr(app._headless_prompt("explain this:", open(piped.name, encoding="utf-8"))))
check("and is the whole prompt when -p has none",
      app._headless_prompt("", open(piped.name, encoding="utf-8")) == "line one\nline two")


class Socketish:
    """A stdin that is neither a terminal nor a pipe, and never closes."""
    read_called = False

    def fileno(self):
        raise OSError("not a real file")

    def isatty(self):
        return False

    def read(self):
        Socketish.read_called = True
        return "should not be read"


check("a stdin nobody sent anything on is not waited on when -p has a prompt",
      app._headless_prompt("just this", Socketish()) == "just this"
      and not Socketish.read_called)


print("\n--- a turn, reported ---")


class Scripted(providers.Provider):
    name = "scripted"
    label = "Scripted"
    needs_key = False

    def __init__(self, replies):
        super().__init__({"model": "scripted-1"})
        self.replies = list(replies)

    def ready(self):
        return ""

    async def stream(self, messages, max_tokens=None, tools=None):
        yield {"text": self.replies.pop(0) if self.replies else "done."}
        yield {"done": True, "prompt_tokens": 100, "completion_tokens": 10,
               "total_seconds": 0.0, "eval_seconds": 0.0}


here = tempfile.mkdtemp(prefix="headless-work-")
replies = [
    '<tool_call>{"name": "list_dir", "arguments": {"dirpath": "%s"}}</tool_call>'
    % here.replace("\\", "/"),
    '<tool_call>{"name": "read_file", "arguments": {"filepath": "%s"}}</tool_call>'
    % os.path.join(here, "missing.txt").replace("\\", "/"),
    "The directory is empty.",
]
saved_active, saved_startup = providers._active, providers.apply_startup
providers.apply_startup = lambda: None
providers._active = Scripted(replies)
real_out = sys.stdout
captured = io.StringIO()
# Run from the directory being looked at: a read outside the working directory
# is asked about (test_trust.py), and under -p nothing can answer.
was_in = os.getcwd()
os.chdir(here)
try:
    sys.stdout = captured
    with contextlib.redirect_stderr(io.StringIO()):
        status = app._headless(app._parse_args(["-p", "what is in here?", "--json"]), "")
finally:
    sys.stdout = real_out
    providers._active = saved_active
    os.chdir(was_in)
try:
    report = json.loads(captured.getvalue())
except ValueError:
    report = {}
check("stdout is one JSON object and nothing else", bool(report) and status == 0,
      captured.getvalue()[:200])
check("with the answer", report.get("text") == "The directory is empty.", report.get("text"))
calls = report.get("tool_calls") or []
check("the tool calls in order", [c.get("name") for c in calls] == ["list_dir", "read_file"],
      str([c.get("name") for c in calls]))
check("each with how it ended", [c.get("outcome") for c in calls] == ["ok", "error"],
      str([c.get("outcome") for c in calls]))
check("and what it was called with", calls and calls[0].get("arguments", {}).get("dirpath"))
check("tokens summed over the turn's three requests",
      report.get("tokens") == {"prompt": 300, "completion": 30, "total": 330, "requests": 3},
      str(report.get("tokens")))
check("the time it took, the model, and no error",
      isinstance(report.get("seconds"), (int, float)) and report.get("model") == "scripted-1"
      and report.get("error") == "", str({k: report.get(k) for k in ("seconds", "model", "error")}))
check("the call log is put away afterwards", tools.call_log is None)

print("\n--- plain text, and failures ---")
providers._active = Scripted(["Just the answer."])
captured = io.StringIO()
try:
    sys.stdout = captured
    with contextlib.redirect_stderr(io.StringIO()):
        status = app._headless(app._parse_args(["-p", "hi"]), "")
finally:
    sys.stdout = real_out
    providers._active = saved_active
check("without --json stdout is the answer alone",
      captured.getvalue() == "Just the answer.\n" and status == 0, repr(captured.getvalue()))


class Thinker(Scripted):
    async def stream(self, messages, max_tokens=None, tools=None):
        yield {"thinking": "SECRET-THOUGHT"}
        async for chunk in Scripted.stream(self, messages, max_tokens, tools):
            yield chunk


for flags, label in ((["-p", "hi"], "plain"), (["-p", "hi", "--json"], "--json")):
    providers._active = Thinker(["Just the answer."])
    captured, drawn = io.StringIO(), io.StringIO()
    saved_show = config.SHOW_THINKING
    config.SHOW_THINKING = True
    try:
        sys.stdout = captured
        with contextlib.redirect_stderr(drawn):
            status = app._headless(app._parse_args(flags), "")
    finally:
        sys.stdout = real_out
        providers._active = saved_active
        config.SHOW_THINKING = saved_show
    check(f"{label}: nothing of the turn is drawn on stderr - no thinking, "
          f"no token line, no spinner",
          status == 0 and "SECRET-THOUGHT" not in drawn.getvalue()
          and "TPS" not in drawn.getvalue() and "tokens" not in drawn.getvalue(),
          repr(drawn.getvalue()[:200]))

providers._active = Thinker(["Just the answer."])
captured, drawn = io.StringIO(), io.StringIO()
saved_show = config.SHOW_THINKING
config.SHOW_THINKING = True
try:
    sys.stdout = captured
    with contextlib.redirect_stderr(drawn):
        status = app._headless(app._parse_args(["-p", "hi", "--verbose"]), "")
finally:
    sys.stdout = real_out
    providers._active = saved_active
    config.SHOW_THINKING = saved_show
check("--verbose draws it on stderr after all",
      "SECRET-THOUGHT" in drawn.getvalue(), repr(drawn.getvalue()[:200]))
check("and as plain text when stderr is not a terminal",
      "\x1b[" not in drawn.getvalue() and "\r" not in drawn.getvalue(),
      repr(drawn.getvalue()[:200]))
check("stdout is still the answer alone",
      captured.getvalue() == "Just the answer.\n", repr(captured.getvalue()))

sink = config.HeadlessOutput(io.StringIO())
with contextlib.redirect_stdout(sink):
    print("dropped")
    with config.speaking():
        print("\x1b[33m⚠ Approval Required\x1b[0m")
check("an approval still gets through, uncoloured",
      sink.target.getvalue() == "⚠ Approval Required\n", repr(sink.target.getvalue()))


import builtins                           # noqa: E402
from aetheris import tui                  # noqa: E402

sink = config.HeadlessOutput(io.StringIO())
real_input = builtins.input
builtins.input = lambda prompt="": (_ for _ in ()).throw(EOFError)
try:
    with contextlib.redirect_stdout(sink), config.speaking():
        answer = tui.ask_the_driver("Write File - approval required", [("path", "x")],
                                    [("y", "Allow"), ("n", "Deny")], "Allow? ")
finally:
    builtins.input = real_input
check("an approval nobody can answer under -p is a no, and says how to allow it",
      answer is None and "--auto-allow" in sink.target.getvalue(), repr(sink.target.getvalue()))

from aetheris import tools                # noqa: E402
config.AUTO_ALLOW = False
builtins.input = lambda prompt="": (_ for _ in ()).throw(EOFError)
target = os.path.join(tempfile.mkdtemp(prefix="headless-write-"), "x.txt")
try:
    with contextlib.redirect_stdout(config.HeadlessOutput(io.StringIO())), config.speaking():
        result = tools.dispatch_tool("write_file", {"filepath": target, "content": "x\n"})
finally:
    builtins.input = real_input
check("the model is told nobody could approve it, not that the user said no",
      "User denied" not in result and "no one to approve it" in result
      and not os.path.exists(target), result)


class Broken(Scripted):
    def ready(self):
        return "no API key (TEST_KEY)"


providers._active = Broken([])
captured, errors = io.StringIO(), io.StringIO()
try:
    sys.stdout = captured
    with contextlib.redirect_stderr(errors):
        status = app._headless(app._parse_args(["-p", "hi", "--json"]), "")
finally:
    sys.stdout = real_out
    providers._active = saved_active
    providers.apply_startup = saved_startup
report = json.loads(captured.getvalue() or "{}")
check("a provider that is not ready exits 1", status == 1, str(status))
check("and the JSON says why", "no API key" in report.get("error", ""), report.get("error"))

environment = dict(os.environ, PYTHONPATH=ROOT, AETHERIS_ACCEPT_TERMS="1",
                   AETHERIS_HOME=HOME, PYTHONIOENCODING="utf-8")
empty = subprocess.run([sys.executable, "-m", "aetheris", "-p"], input="",
                       capture_output=True, text=True, env=environment, cwd=here, timeout=60)
check("nothing to answer is a usage error (2), said on stderr",
      empty.returncode == 2 and not empty.stdout and "nothing to answer" in empty.stderr,
      f"{empty.returncode} {empty.stderr.strip()[:120]}")
from aetheris import session
saving, titled = config.SAVE_CHAT_HISTORY, config.SESSION_TITLE
config.SAVE_CHAT_HISTORY, config.SESSION_TITLE = True, "same name"
for sid in ("20260101-000000-000001", "20260101-000000-000002"):
    session.save_session([{"role": "user", "content": "hello"}], sid)
config.SAVE_CHAT_HISTORY, config.SESSION_TITLE = saving, titled
for asked, says in ((["--resume", "no-such-session"], "No saved session matches"),
                    (["--resume", "same name"], "matches 2 sessions"),
                    (["-c"], "No saved session was last worked on here")):
    done = subprocess.run([sys.executable, "-m", "aetheris", "-p", "hi", *asked],
                          stdin=subprocess.DEVNULL, capture_output=True, text=True, encoding="utf-8",
                          env=environment, cwd=tempfile.mkdtemp(prefix="headless-elsewhere-"), timeout=60)
    check(f"{' '.join(asked)} that finds no one session is said on stderr, not as the answer",
          done.returncode == 1 and not done.stdout and says in done.stderr,
          f"{done.returncode} out={done.stdout.strip()[:120]!r} err={done.stderr.strip()[-160:]!r}")

print("\n--- --output-format stream-json: one event per line, as it happens ---")
args = app._parse_args(["-p", "x", "--output-format", "json"])
check("--output-format json is --json", args.json_out)
with contextlib.redirect_stderr(io.StringIO()):
    try:
        app._parse_args(["-p", "x", "--json", "--output-format", "stream-json"])
        refused = False
    except SystemExit as stop:
        refused = stop.code == 2
check("--json with another format is a usage error", refused)

saved_startup = providers.apply_startup
providers.apply_startup = lambda: None
providers._active = Scripted([
    '<tool_call>{"name": "list_dir", "arguments": {"dirpath": "%s"}}</tool_call>'
    % here.replace("\\", "/"),
    "All done here.",
])
captured = io.StringIO()
os.chdir(here)
try:
    sys.stdout = captured
    with contextlib.redirect_stderr(io.StringIO()):
        status = app._headless(app._parse_args(
            ["-p", "look", "--output-format", "stream-json"]), "")
finally:
    sys.stdout = real_out
    providers._active = saved_active
    providers.apply_startup = saved_startup
    os.chdir(was_in)
try:
    stream = [json.loads(line) for line in captured.getvalue().splitlines()]
except ValueError:
    stream = []
kinds = [event.get("type") for event in stream]
check("every line is a JSON object", bool(stream) and status == 0, captured.getvalue()[:300])
check("start first, result last", kinds[:1] == ["start"] and kinds[-1:] == ["result"],
      str(kinds))
check("the tool call is announced before its result",
      "tool_use" in kinds and kinds.index("tool_use") < kinds.index("tool_result"), str(kinds))
used = next((e for e in stream if e.get("type") == "tool_use"), {})
done = next((e for e in stream if e.get("type") == "tool_result"), {})
check("with its name and arguments", used.get("name") == "list_dir"
      and used.get("arguments", {}).get("dirpath"), str(used))
check("and how it ended, with what it returned",
      done.get("outcome") == "ok" and isinstance(done.get("result"), str), str(done)[:200])
said = "".join(e.get("text", "") for e in stream if e.get("type") == "text")
check("the answer arrives as text events, without the tool-call tag",
      "All done here." in said and "<tool_call>" not in said, repr(said))
check("the result is the --json report", stream[-1].get("text") == "All done here."
      and stream[-1].get("error") == "" and len(stream[-1].get("tool_calls", [])) == 1,
      str(stream[-1])[:200])
from aetheris import events   # noqa: E402
check("and nothing is listening afterwards", not events.listening())


print("\n--- Claude Code's run flags ---")
from aetheris import llm_client, permissions, systemprompt   # noqa: E402

flags = app._parse_args(["-p", "x", "--allowedTools", "Bash(git log *),Read", "Edit",
                         "--disallowed-tools", "Bash(rm *)", "write_file",
                         "--max-turns", "2", "--model", "other-m",
                         "--append-system-prompt", "Answer in French."])
check("rules are one per argument, or split by commas outside brackets",
      flags.allowed == ["Bash(git log *)", "Read", "Edit"]
      and flags.disallowed == ["Bash(rm *)", "write_file"], str(flags.allowed))
check("--max-turns and --model are read", flags.max_turns == 2 and flags.model == "other-m")
for bad, why in ((["--model", "x"], "only mean"), (["-p", "x", "--max-turns", "0"], "1 or more"),
                 (["--allowedTools", "write_file()"], "cannot be used")):
    said = io.StringIO()
    try:
        with contextlib.redirect_stderr(said):
            app._parse_args(bad)
        refused = False
    except SystemExit:
        refused = why in said.getvalue()
    check(f"refused: {' '.join(bad)}", refused, said.getvalue()[-160:])

app._apply_run_flags(flags)
try:
    check("an allowed rule runs without asking",
          permissions.decide("run_cmd", {"command": "git log -3"})[0] == "allow")
    check("a disallowed one is refused",
          permissions.decide("run_cmd", {"command": "rm -rf x"})[0] == "deny")
    native = [schema["name"] for schema in llm_client.native_tools()]
    check("a bare disallowed name is out of the model's sight, a scoped one is not",
          "write_file" not in native and "run_cmd" in native and "read_file" in native)
    listed = systemprompt.toolspec.prompt_schema(exclude=systemprompt._removed())
    check("in the text protocol's listing too",
          '"name": "write_file"' not in listed and '"name": "run_cmd"' in listed)
    check("the appended text closes the system prompt, ahead of a summary",
          app._compose_system_prompt("\n\n<SUMMARY>s</SUMMARY>").endswith(
              "Answer in French.\n\n<SUMMARY>s</SUMMARY>"))
finally:
    permissions.release("--allowedTools")
    permissions.release("--disallowedTools")
    permissions._removed.clear()
    app.APPENDED_PROMPT = ""

loop = '<tool_call>{"name": "list_dir", "arguments": {"dirpath": "."}}</tool_call>'
saved_active = providers._active
seen_models = []


class Looping(Scripted):
    async def stream(self, messages, max_tokens=None, tools=None):
        seen_models.append(providers.current().model)
        async for chunk in super().stream(messages, max_tokens, tools):
            yield chunk


providers._active = Looping([f"step {n}.\n" + loop for n in range(5)])
captured, errors = io.StringIO(), io.StringIO()
os.chdir(here)
try:
    sys.stdout = captured
    with contextlib.redirect_stderr(errors):
        status = app._headless(app._parse_args(["-p", "go", "--max-turns", "2", "--json"]), "")
finally:
    sys.stdout = real_out
    providers._active = saved_active
    llm_client.MAX_REQUESTS = 0
    os.chdir(was_in)
report = json.loads(captured.getvalue() or "{}")
check("--max-turns stops the turn after that many requests",
      report.get("tokens", {}).get("requests") == 2 and status == 1
      and "--max-turns 2" in report.get("error", ""), str(report)[:200])
check("with what the model last said as the answer", report.get("text") == "step 1.",
      report.get("text"))

import asyncio  # noqa: E402
counted = Looping([loop] * 6)
providers._active = counted
seen_models.clear()
resumed = [{"role": "system", "content": "s"}, {"role": "user", "content": "old"},
           {"role": "assistant", "content": "OLD ANSWER"}, {"role": "user", "content": "new"}]
llm_client.MAX_REQUESTS, llm_client.requests_made = 1, 0
os.chdir(here)
try:
    with contextlib.redirect_stdout(io.StringIO()):
        answer = asyncio.run(llm_client.chat_turn(resumed))
        # A Stop hook or a deepthink stage runs another turn in the same -p run.
        asyncio.run(llm_client.chat_turn(resumed + [{"role": "user", "content": "more"}]))
finally:
    providers._active = saved_active
    llm_client.MAX_REQUESTS = 0
    os.chdir(was_in)
check("a resumed run cut short says nothing rather than the last prompt's answer",
      "OLD ANSWER" not in answer, repr(answer))
check("the ceiling holds across every turn of one run, not each turn's own",
      len(seen_models) == 1 and llm_client.stopped_at_limit, str(len(seen_models)))

# "Tool call limit reached - carry on?" has nobody to answer it under -p: input
# is closed, so it was a no, and a run with --auto-allow stopped after ten calls
# with "Tool usage stopped." as its answer. --max-turns is -p's ceiling.
for name in ("a", "b", "c", "d"):
    os.makedirs(os.path.join(here, name), exist_ok=True)
providers._active = Scripted(
    ['<tool_call>{"name": "list_dir", "arguments": {"dirpath": "%s"}}</tool_call>'
     % os.path.join(here, name).replace("\\", "/") for name in "abcd"] + ["all four listed."])
saved_limit, config.MAX_TOOL_CALLS = config.MAX_TOOL_CALLS, 2
captured = io.StringIO()
os.chdir(here)
try:
    sys.stdout = captured
    with contextlib.redirect_stderr(io.StringIO()):
        status = app._headless(app._parse_args(["-p", "go", "--json", "--auto-allow"]), "")
finally:
    sys.stdout = real_out
    providers._active = saved_active
    config.MAX_TOOL_CALLS = saved_limit
    os.chdir(was_in)
report = json.loads(captured.getvalue() or "{}")
check("-p does not stop at MAX_TOOL_CALLS to ask a question nobody can answer",
      status == 0 and report.get("text") == "all four listed."
      and len(report.get("tool_calls") or []) == 4, str(report)[:300])
check("and the setting is what it was afterwards", config.MAX_TOOL_CALLS == saved_limit)

providers._active = Scripted(["fine."])
real_for_agent = providers.for_agent
providers.for_agent = lambda spec: Scripted(["on " + spec + "."])
captured = io.StringIO()
try:
    sys.stdout = captured
    with contextlib.redirect_stderr(io.StringIO()):
        status = app._headless(app._parse_args(["-p", "hi", "--model", "other-m"]), "")
    after = providers.current().model
finally:
    sys.stdout = real_out
    providers.for_agent = real_for_agent
    providers._active = saved_active
check("--model answers on that model", captured.getvalue().strip() == "on other-m.",
      captured.getvalue())
check("and leaves the session's own provider as it was", after == "scripted-1", after)

print()
if failures:
    print(f"{len(failures)} FAILURE(S): {failures}")
    sys.exit(1)
print("headless checks passed")
