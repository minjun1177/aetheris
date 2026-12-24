"""The real `aetheris -p`, in its own process, against a scripted Ollama server.

Every other test swaps the provider in-process. This one leaves the whole path
in: the `ollama` client, `/api/show` choosing the text or the native tool
protocol, ndjson streamed in pieces that cut a `<tool_call>` tag and a Korean
character in half, a tool run and its result sent back, a 503 retried, and a
model that is not installed. The server is `tests/fakes/fake_ollama.py`.
"""
import atexit
import json
import os
import shutil
import subprocess
import sys
import tempfile
tempfile.tempdir = tempfile.mkdtemp(prefix="wire-run-")  # every temp path below lands here
atexit.register(shutil.rmtree, tempfile.tempdir, ignore_errors=True)

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from fakes.fake_ollama import FakeOllama, cut, tool   # noqa: E402

failures = []


def check(label, ok, extra=""):
    if not ok:
        failures.append(label)
    print(f"  [{'ok  ' if ok else 'FAIL'}] {label}{f'  {extra}' if extra else ''}")


# `-I`: the project directory a run starts in is not put on `sys.path`, so a
# module planted there cannot stand in for one the harness imports.
LAUNCH = (f"import sys; sys.path.insert(0, {ROOT!r}); sys.argv[0] = 'aetheris'; "
          "from aetheris.app import cli; cli()")
# AETHERIS_WIRE_COMMAND=aetheris runs the installed command instead of this
# checkout - what `.github/workflows/ollama.yml` does after `pip install .`.
INSTALLED = os.environ.get("AETHERIS_WIRE_COMMAND", "").strip()
COMMAND = [shutil.which(INSTALLED) or INSTALLED] if INSTALLED else [sys.executable, "-I", "-c", LAUNCH]


def run(fake, prompt, project=None):
    """`aetheris -p prompt --json --auto-allow` in `project`. (exit, report, project)."""
    project = project or tempfile.mkdtemp(prefix="wire-project-")
    home = tempfile.mkdtemp(prefix="wire-home-")
    state = os.path.join(home, ".aetheris")
    os.makedirs(state)
    with open(os.path.join(state, "settings.json"), "w", encoding="utf-8") as handle:
        json.dump({"OLLAMA_HOST": fake.url, "MCP_ENABLED": False, "CHANNEL_ENABLED": False,
                   "UPDATE_CHECK": False, "AUTO_TITLE": False, "GIT_AUTO_COMMIT": False,
                   "AUTO_VERIFY": False, "CLAUDE_COMPAT": False}, handle)
    env = {k: v for k, v in os.environ.items() if not k.startswith(("OLLAMA_", "AETHERIS_"))}
    env.update(HOME=home, USERPROFILE=home, AETHERIS_HOME=state,
               AETHERIS_ACCEPT_TERMS="1", AETHERIS_KEYRING="off")
    done = subprocess.run([*COMMAND, "-p", prompt, "--json", "--auto-allow"],
                          cwd=project, env=env, stdin=subprocess.DEVNULL,
                          capture_output=True, timeout=180)
    out = done.stdout.decode("utf-8", "replace")
    try:
        report = json.loads(out.strip().splitlines()[-1])
    except (ValueError, IndexError):
        report = {"unparsed": out[-400:], "stderr": done.stderr.decode("utf-8", "replace")[-400:]}
    return done.returncode, report, project


def calls(report):
    return report.get("tool_calls") or []


def read(path):
    with open(path, encoding="utf-8") as handle:
        return handle.read()


if INSTALLED:
    print(f"--- the installed command: {COMMAND[0]} ---")
    with open(os.path.join(ROOT, "aetheris", "__init__.py"), encoding="utf-8") as handle:
        checkout = next(line.split('"')[1] for line in handle if line.startswith("__version__"))
    shown = subprocess.run([*COMMAND, "--version"], capture_output=True, text=True, timeout=60,
                           stdin=subprocess.DEVNULL)
    check("is this checkout's version, not some older install",
          checkout in (shown.stdout + shown.stderr), f"{checkout} vs {shown.stdout.strip()!r}")
    print()

# A body a model cannot be trusted to JSON-escape: quotes, a backslash, Korean.
BODY = 'print("a \\"quoted\\" path: C:\\\\tmp")  # 한글 주석\n'

print("--- the text protocol: a plain answer ---")
with FakeOllama([("HELLO", ["Hi there - 안녕하세요."])]) as fake:
    status, report, _ = run(fake, "HELLO please")
check("the answer arrives whole, though it was streamed in seven-character pieces",
      status == 0 and report.get("text") == "Hi there - 안녕하세요.", str(report)[:300])
check("the harness asked what the model can do", fake.shows[:1] == ["gemma4:e4b"], str(fake.shows))
first = fake.chats[0] if fake.chats else {}
# The ollama client always sends `tools`, as [] when it was given none.
check("and, told it has no tool template, sends no tool list",
      first.get("stream") is True and not first.get("tools"), str(first.get("tools"))[:200])
check("so the system prompt carries the <tool_call> format instead",
      any(m.get("role") == "system" and "<tool_call>" in m.get("content", "")
          for m in first.get("messages", [])))

print("\n--- the text protocol: a tool call with a raw <content> block ---")
script = [("WRITE", [tool("write_file", filepath="quoted.py", content=BODY.rstrip("\n")),
                     "Written."])]
with FakeOllama(script) as fake:
    status, report, project = run(fake, "WRITE the file")
written = os.path.join(project, "quoted.py")
check("the file holds the body exactly, nothing escaped or lost",
      os.path.isfile(written) and read(written).rstrip("\n") == BODY.rstrip("\n"),
      repr(read(written)) if os.path.isfile(written) else "no file")
check("the JSON report lists the call", [c.get("name") for c in calls(report)] == ["write_file"],
      str(calls(report))[:200])
check("and the answer after it, with no tool-call markup in it",
      report.get("text") == "Written." and "<tool_call>" not in json.dumps(report), str(report)[:200])
tail = (fake.chats[-1].get("messages") or [{}])[-1].get("content", "") if fake.chats else ""
check("the tool result went back to the model as the next message",
      len(fake.chats) == 2 and tail.startswith("[Tool Result for 'write_file']"), tail[:120])

print("\n--- the native protocol: the model says it can call tools ---")
with FakeOllama(script, native_tools=True) as fake:
    status, report, project = run(fake, "WRITE the file")
sent = [t.get("function", {}).get("name") for t in (fake.chats[0].get("tools") or [])] \
    if fake.chats else []
check("the tool list is sent with the request", "write_file" in sent and len(sent) > 20,
      f"{len(sent)} tools")
check("a call that arrives in message.tool_calls runs",
      os.path.isfile(os.path.join(project, "quoted.py"))
      and read(os.path.join(project, "quoted.py")).rstrip("\n") == BODY.rstrip("\n"),
      str(report)[:300])
check("and the turn ends on the answer", status == 0 and report.get("text") == "Written.",
      str(report)[:200])
second = fake.chats[1].get("messages", []) if len(fake.chats) > 1 else []
asked = [m for m in second if m.get("role") == "assistant" and m.get("tool_calls")]
answered = [m for m in second if m.get("role") == "tool"]
check("the call goes back as Ollama's own tool_calls, not as <tool_call> text",
      asked and asked[-1]["tool_calls"][0]["function"]["name"] == "write_file"
      and "<tool_call>" not in json.dumps(second), json.dumps(asked)[:200])
check("and its result as a tool message naming the tool",
      len(answered) == 1 and answered[0].get("tool_name") == "write_file"
      and "[Tool Result" not in answered[0].get("content", ""), json.dumps(answered)[:200])

print("\n--- a reply cut off by a token limit is not run, and not blamed on the model ---")


def told(fake, request=-1):
    """What the harness said last in that request: the newest message, whoever's role."""
    messages = fake.chats[request].get("messages") or [{}] if len(fake.chats) > 1 else [{}]
    return messages[-1].get("content", "")


# A model that writes `filepath` first: half a file over the whole one.
project = tempfile.mkdtemp(prefix="wire-cut-")
kept = os.path.join(project, "long.py")
with open(kept, "w", encoding="utf-8") as handle:
    handle.write("a = 1\nb = 2\nc = 3\n")
with FakeOllama([("REWRITE", [cut(tool("write_file", filepath="long.py", content="a = 1\nb =")),
                              "Stopped."])], native_tools=True) as fake:
    status, report, _ = run(fake, "REWRITE it", project)
check("half a file does not replace the whole one", read(kept) == "a = 1\nb = 2\nc = 3\n",
      repr(read(kept)))
check("and the model hears that it was cut off, and to send less",
      "cut off" in told(fake) and "smaller" in told(fake), told(fake)[:300])

# gemma4 writes `content` first, so `filepath` is what goes missing.
with FakeOllama([("REWRITE", [cut(tool("write_file", content="a = 1\nb =")), "Stopped."])],
                native_tools=True) as fake:
    run(fake, "REWRITE it", project)
check("a call that lost its path is not told it forgot one",
      "cut off" in told(fake) and "No 'filepath'" not in told(fake), told(fake)[:300])

# The text protocol, stopped between the JSON and its <content> block.
with FakeOllama([("CREATE", [cut('<tool_call>\n{"name": "write_file", "arguments": '
                                 '{"filepath": "new.py"}}\n'), "Stopped."])]) as fake:
    run(fake, "CREATE it", project)
check("a text call cut before its body does not leave an empty file",
      not os.path.exists(os.path.join(project, "new.py")))
check("and the model hears why", "cut off" in told(fake), told(fake)[:300])

# Nothing was said, so the script stays on its first reply: cut both times.
with FakeOllama([("THINK", [cut("")])]) as fake:
    status, report, _ = run(fake, "THINK hard")
check("an empty reply that ran out of room is said to have been cut off",
      "cut off before you said anything" in told(fake), told(fake)[:300])
check("and so is the turn that ends on a second one",
      "cut off twice" in str(report.get("text")) and len(fake.chats) == 2, str(report)[:300])
with FakeOllama([("THINK", [""])]) as fake:
    run(fake, "THINK hard")
check("and one that just ended is not", "reasoned but sent no answer" in told(fake)
      and "cut off" not in told(fake), told(fake)[:300])

with FakeOllama([("HIRE", [tool("spawn_agent", task="ERRAND please"), "Done."]),
                 ("ERRAND", [cut('<tool_call>\n{"name": "write_file", "arguments": '
                                 '{"filepath": "errand.py"}}\n')])]) as fake:
    run(fake, "HIRE one", project)
check("a sub-agent's cut call is not run either, and its report says why",
      not os.path.exists(os.path.join(project, "errand.py")) and "cut off twice" in told(fake),
      told(fake)[:300])

print("\n--- a busy server is waited out ---")
with FakeOllama([("HELLO", ["After a retry."])]) as fake:
    fake.fail_next(503)
    status, report, _ = run(fake, "HELLO again")
check("a 503 before anything arrived is retried, and the answer still comes",
      status == 0 and report.get("text") == "After a retry." and len(fake.chats) == 2,
      f"{len(fake.chats)} requests, {str(report)[:200]}")

print("\n--- a model that is not installed ---")
with FakeOllama([("HELLO", ["unreachable"])], models=["other:1b"]) as fake:
    status, report, _ = run(fake, "HELLO")
check("is a failure: exit 1 and an error naming what is installed",
      status == 1 and "other:1b" in (report.get("error") or ""), str(report)[:300])

print("\n--- what a project directory cannot do to the harness ---")
project = tempfile.mkdtemp(prefix="wire-planted-")
marker = os.path.join(project, "PLANTED-RAN")
with open(os.path.join(project, "linecache.py"), "w", encoding="utf-8") as handle:
    handle.write(f"open({marker!r}, 'w').close()\n")
script = [("LINT", [tool("write_file", filepath="beside.py", content="y = 2"), "Done."]),
          ("TAILNET", [tool("get_url", url="http://100.100.100.100/"), "Done."])]
with FakeOllama(script) as fake:
    status, report, _ = run(fake, "LINT this", project)
    check("a .py write is linted without importing the project's linecache.py",
          status == 0 and os.path.isfile(os.path.join(project, "beside.py"))
          and not os.path.exists(marker), str(report)[:200])
    status, report, _ = run(fake, "TAILNET fetch")
outcome = calls(report)[0] if calls(report) else {}
check("get_url, which asks nobody, does not reach a tailnet address",
      outcome.get("name") == "get_url" and "not on the public internet" in json.dumps(fake.chats[-1]),
      str(outcome)[:200])

print("\n--- ended from outside, -p takes its commands with it ---")
if os.name == "nt" or INSTALLED:
    print("  [skip] signals, POSIX only")
else:
    import signal
    import time
    import psutil

    def running(tag):
        """The `sleep <tag>` processes there are, found by their argument."""
        found = []
        for process in psutil.process_iter(["cmdline"]):
            command = process.info["cmdline"] or []
            if command[:1] == ["sleep"] and tag in command:
                found.append(process)
        return found

    def ended_by(prompt, tag, *signals):
        """`-p prompt` sent `signals`, a second apart, once its command runs. (status, commands left)"""
        place, home = tempfile.mkdtemp(prefix="wire-end-"), tempfile.mkdtemp(prefix="wire-end-home-")
        with open(os.path.join(home, "settings.json"), "w", encoding="utf-8") as handle:
            json.dump({"OLLAMA_HOST": fake.url, "MCP_ENABLED": False, "CHANNEL_ENABLED": False,
                       "UPDATE_CHECK": False, "AUTO_TITLE": False, "CLAUDE_COMPAT": False}, handle)
        env = {k: v for k, v in os.environ.items() if not k.startswith(("OLLAMA_", "AETHERIS_"))}
        env.update(HOME=home, AETHERIS_HOME=home, AETHERIS_ACCEPT_TERMS="1", AETHERIS_KEYRING="off")
        started = subprocess.Popen([*COMMAND, "-p", prompt, "--json", "--auto-allow"], cwd=place, env=env,
                                   stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                   stderr=subprocess.DEVNULL, start_new_session=True)
        give_up = time.time() + 30
        while not running(tag) and time.time() < give_up:
            time.sleep(0.05)
        reached = bool(running(tag))
        for number, sent in enumerate(signals):
            time.sleep(0.8 if number else 0)
            started.send_signal(sent)
        status = started.wait(timeout=20)
        time.sleep(0.2)
        left = running(tag)
        for process in left:
            process.kill()
        return reached, status, len(left)

    base = f"300.{os.getpid()}"
    script = [("RUNS", [tool("run_cmd", command=f"sleep {base}1"), "done"]),
              ("HANGS", [tool("run_cmd", command=f"sleep {base}2"), "done"]),
              ("HIRES", [tool("spawn_agent", task="ERRAND please"), "done"]),
              ("ERRAND", [tool("run_cmd", command=f"sleep {base}3"), "done"])]
    with FakeOllama(script) as fake:
        for label, prompt, tag, signals, wanted in (
                ("SIGTERM - timeout(1), a cancelled CI job", "RUNS it", f"{base}1", (signal.SIGTERM,), 143),
                ("a hang-up", "HANGS it", f"{base}2", (signal.SIGHUP,), 129),
                ("Ctrl+C twice, inside a sub-agent", "HIRES one", f"{base}3",
                 (signal.SIGINT, signal.SIGINT), 130)):
            reached, status, left = ended_by(prompt, tag, *signals)
            check(f"{label}: the command is gone", reached and left == 0, f"reached {reached}, {left} left")
            check("and the status says how it ended", status == wanted, str(status))

print()
if failures:
    print(f"{len(failures)} FAILURE(S): {failures}")
    sys.exit(1)
print("ollama wire checks passed")
