"""While a reply streams: the spinner says which tool call is being written,
that a refused request is being retried, and Ctrl+O shows or hides the
thinking there and then, with everything else typed kept for the prompt."""
import asyncio
import atexit
import contextlib
import io
import os
import re
import shutil
import sys
import tempfile
tempfile.tempdir = tempfile.mkdtemp(prefix="stream_spin-run-")  # every temp path below lands here
atexit.register(shutil.rmtree, tempfile.tempdir, ignore_errors=True)

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("AETHERIS_HOME", tempfile.mkdtemp(prefix="stream-spin-home-"))

from aetheris import config          # noqa: E402
config.MCP_ENABLED = False
config.SAVE_CHAT_HISTORY = False
from aetheris import llm_client, providers, toolspin, tui   # noqa: E402

failures = []


def check(label, ok, extra=""):
    if not ok:
        failures.append(label)
    print(f"  [{'ok  ' if ok else 'FAIL'}] {label}{f'  {extra}' if extra else ''}")


class Terminal(io.StringIO):
    def isatty(self):
        return True


class Scripted(providers.Provider):
    name = label = "scripted"
    needs_key = False

    def __init__(self, steps, fail_first=False):
        super().__init__({"model": "s-1"})
        self.steps, self.fail_first, self.calls = steps, fail_first, 0

    def ready(self):
        return ""

    async def stream(self, messages, max_tokens=None, tools=None):
        self.calls += 1
        if self.fail_first and self.calls == 1:
            raise ConnectionError("refused")
        for step in self.steps:
            if callable(step):
                step()
                continue
            yield step
            await asyncio.sleep(0.3)
        yield {"done": True}


def run(steps, **kw):
    saved, provider = providers._active, Scripted(steps, **kw)
    providers._active = provider
    screen, real = Terminal(), sys.stdout
    sys.stdout = screen
    try:
        answer = asyncio.run(llm_client.stream_reply([{"role": "user", "content": "hi"}]))
    finally:
        sys.stdout = real
        providers._active = saved
    return answer, re.sub(r"\x1b\[[0-9;]*[A-Za-z]", "", screen.getvalue())


print("--- while it thinks ---")
order = "·✢*✶✻✽"
sizes = [order.index(frame[0]) for frame in getattr(toolspin, "THINKING", ("·", "✽"))]
check("the star grows and shrinks a step at a time, the end of the loop included",
      set(sizes) == set(range(6))
      and all(abs(a - b) == 1 for a, b in zip(sizes, sizes[1:] + sizes[:1])), str(sizes))


class Slow(Scripted):
    async def stream(self, messages, max_tokens=None, tools=None):
        await asyncio.sleep(1.5)
        yield {"text": "Done."}
        yield {"done": True}


provider, screen, real = Slow([]), Terminal(), sys.stdout
saved, providers._active, sys.stdout = providers._active, provider, screen
try:
    asyncio.run(llm_client.stream_reply([{"role": "user", "content": "hi"}]))
finally:
    sys.stdout, providers._active = real, saved
drawn = re.findall(r"(\S+) thinking…( \(\d+s\))?", re.sub(r"\x1b\[[0-9;]*[A-Za-z]", "", screen.getvalue()))
frames = [frame for frame, _ in drawn]
check("every frame is drawn in turn", len(frames) >= 6 and frames == [
    toolspin.THINKING[i % len(toolspin.THINKING)] for i in range(len(frames))]
    if hasattr(toolspin, "THINKING") else False, str(frames))
check("and after a second it says how long it has been",
      drawn[0][1] == "" and re.fullmatch(r" \(\d+s\)", drawn[-1][1]) is not None,
      str(drawn[-1:]))

print("\n--- the words ---")
check("a test run", toolspin.word_for("run_cmd", {"command": "python -m pytest -q"})[0] == "Running tests")
check("a build", toolspin.word_for("run_cmd", {"command": "make -j4"})[0] == "Compiling")
check("anything else runs", toolspin.word_for("run_cmd", {"command": "ls -la"})[0] == "Running")
word, _, detail = toolspin.partial_call('{"name": "write_file", "arguments": {"filepath": "src/app.py", "content": "' + "x" * 1500)
check("a half-written call is read", word == "Writing" and detail.startswith("src/app.py")
      and "1.6k chars" in detail, detail)

print("\n--- a text-protocol call being written ---")
body = "print('hi')\\n" * 200
answer, shown = run([{"text": "I'll write it.\n<tool_call>"},
                     {"text": '{"name": "write_file", "arguments": {"filepath": "app.py", '},
                     {"text": '"content": "' + body[:1000]},
                     {"text": body[1000:] + '"}}</tool_call>'}])
check("the spinner says what is being written", "Writing" in shown and "app.py" in shown, shown[-200:])
check("the call itself never reaches the screen", "print('hi')" not in shown)
check("and the reply still carries it", "<tool_call>" in answer)

print("\n--- a native call being written ---")
answer, shown = run([{"call_progress": ("run_cmd", '{"command": "pytest tests/')},
                     {"call_progress": ("run_cmd", '{"command": "pytest tests/ -q"}')},
                     {"tool_call": {"name": "run_cmd", "id": "1",
                                    "arguments": {"command": "pytest tests/ -q"}}}])
check("it says tests are running", "Running tests" in shown and "pytest tests/" in shown, shown[-200:])

print("\n--- a retry is said on the spinner ---")
saved_delay = providers.retry_delay
providers.retry_delay = lambda error, attempt: 0.4 if attempt == 0 else None
try:
    answer, shown = run([{"text": "fine\n"}], fail_first=True)
finally:
    providers.retry_delay = saved_delay
check("Retrying while it waits", "Retrying" in shown and "fine" in answer, shown[-200:])

print("\n--- Ctrl+O while it streams ---")
from aetheris import screen           # noqa: E402
pressed, on_screen = [], []
saved_watch = tui.watch_keys
tui.watch_keys = lambda on_ctrl_o, on_escape=None: (pressed.append(on_ctrl_o), lambda: None)[1]


def press():
    pressed[-1]()
    on_screen.append("\n".join(row.plain for row in screen.snapshot()))


config.SHOW_THINKING = False
def run_recorded(steps):
    # Through the ledger, as the real screen is, so folding can find the rows.
    saved, provider = providers._active, Scripted(steps)
    providers._active = provider
    real = sys.stdout
    sys.stdout = screen.Recorder(Terminal())
    try:
        return asyncio.run(llm_client.stream_reply([{"role": "user", "content": "hi"}]))
    finally:
        sys.stdout = real
        providers._active = saved


try:
    run_recorded([{"thinking": "first I look at the file\nthen "},
                  press,
                  {"thinking": "I change it\n"},
                  {"text": "Done.\n"},
                  press, press, press, press])
finally:
    tui.watch_keys = saved_watch
opened, folded, again, folded_again, last = on_screen
check("the thought so far is shown at once", "╭─ thinking" in opened
      and "first I look at the file" in opened, opened[-200:])
check("pressed again it folds to one line", "first I look" not in folded
      and "✻ thought" in folded and "Done." in folded, folded[-200:])
check("and opens again where it was, above the answer",
      again.index("then I change it") < again.index("Done."), again[-200:])
check("pressing it over and over adds nothing", folded == folded_again and again == last
      and folded.count("✻") == 1, folded[-200:])
check("the setting follows the last press", config.SHOW_THINKING)
config.SHOW_THINKING = False

tui.typed_ahead = ""
toggles = []
tui._typed("ab\x7fc\x0f한글\x1b[A", lambda: toggles.append(1))
check("Ctrl+O is acted on, the rest is kept", toggles == [1] and tui.typed_ahead == "ac한글",
      repr(tui.typed_ahead))
check("and handed to the next prompt once", tui.take_typed_ahead() == "ac한글" and tui.typed_ahead == "")
tui.take_steered()
shown = io.StringIO()
with contextlib.redirect_stdout(shown):
    tui._typed("look at b.py too\r", lambda: None)
    tui._typed("   \r", lambda: None)
check("Enter queues the line for the turn, and says so",
      tui.steered == ["look at b.py too"] and tui.typed_ahead == ""
      and "queued" in shown.getvalue(), repr(tui.steered))
check("a blank Enter queues nothing, and the queue is handed out once",
      tui.take_steered() == ["look at b.py too"] and tui.take_steered() == [])
check("no terminal, nothing watched", callable(tui.watch_keys(lambda: None)))

print("\n--- Esc stops the reply, where Ctrl+C would ---")
escapes = []
tui._typed("\x1b[A\x1bx", lambda: None, lambda: escapes.append(1))
check("an arrow or Alt+key is not Esc", escapes == [])
tui._typed("\x1b", lambda: None, lambda: escapes.append(1))
check("a lone Esc is", escapes == [1])
tui.typed_ahead = ""

print("\n--- Shift+Tab moves the mode while the model works ---")
from aetheris import modes   # noqa: E402
modes.set_mode("manual")
shown = io.StringIO()
with contextlib.redirect_stdout(shown):
    tui._typed("a\x1b[Zb", lambda: None, lambda: escapes.append(1))
check("one press, one mode on", modes.current() == modes.MODES[1], modes.current())
check("and the new one is shown", "shift+tab to cycle" in shown.getvalue(), shown.getvalue())
check("it is neither Esc nor typing", escapes == [1] and tui.typed_ahead == "ab", repr(tui.typed_ahead))
modes.set_mode("manual")
tui.typed_ahead = ""

print("\n--- an arrow split across two reads is still an arrow ---")


async def split_reads(parts, gap):
    got = []
    feed = tui._escape_aware(asyncio.get_running_loop(),
                             lambda text: tui._typed(text, lambda: None, lambda: got.append("esc")))
    for part in parts:
        feed(part)
        await asyncio.sleep(gap)
    await asyncio.sleep(tui.ESCAPE_WAIT * 3)
    return got


escapes = asyncio.run(split_reads(["ab\x1b", "[A"], 0))
check("\\x1b then [A: no Esc, and no [A typed", escapes == [] and tui.typed_ahead == "ab",
      f"{escapes} {tui.typed_ahead!r}")
tui.typed_ahead = ""
escapes = asyncio.run(split_reads(["\x1b["], 0))
check("an unfinished sequence that never finishes is not Esc either", escapes == [])
tui.typed_ahead = ""
escapes = asyncio.run(split_reads(["\x1b"], 0))
check("a lone Esc at the end of a read is still Esc, a moment later", escapes == ["esc"])
tui.typed_ahead = ""

held = []
tui.watch_keys = lambda on_ctrl_o, on_escape=None: (held.append(on_escape), lambda: None)[1]
saved_stop = tui.can_stop
try:
    tui.can_stop = lambda: True
    try:
        run([{"text": "Working on "}, lambda: held[-1](), {"text": "never seen\n"}])
        stopped = False
    except asyncio.CancelledError:
        stopped = True
    check("Esc cancels the turn", stopped and tui.escaped)
    tui.escaped = False
    tui.can_stop = lambda: False
    answer, _ = run([{"text": "a "}, lambda: held[-1](), {"text": "b\n"}])
    check("but not where nothing is listening for a stop", "b" in answer and not tui.escaped)
finally:
    tui.watch_keys, tui.can_stop = saved_watch, saved_stop

print("\n--- Windows: the console is polled ---")
import types                          # noqa: E402
queue = list("x\x0f") + ["\xe0", "H", "\x1b"]
fake = types.SimpleNamespace(kbhit=lambda: bool(queue), getwch=lambda: queue.pop(0))
sys.modules["msvcrt"] = fake
seen = {"o": 0, "esc": 0}


async def poll_once():
    loop = asyncio.get_running_loop()
    stop = tui._watch_console(loop, lambda: seen.__setitem__("o", seen["o"] + 1),
                              lambda: seen.__setitem__("esc", seen["esc"] + 1))
    await asyncio.sleep(0.12)
    stop()
asyncio.run(poll_once())
del sys.modules["msvcrt"]
check("Ctrl+O, Esc and typing all arrive; the arrow does not",
      seen == {"o": 1, "esc": 1} and tui.take_typed_ahead() == "x", repr(seen))

print()
if failures:
    print(f"{len(failures)} FAILURE(S): {failures}")
    sys.exit(1)
print("stream spinner checks passed")
