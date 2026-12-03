"""While a reply streams: the spinner says which tool call is being written,
that a refused request is being retried, and Ctrl+O shows or hides the
thinking there and then, with everything else typed kept for the prompt."""
import asyncio
import io
import os
import re
import sys
import tempfile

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


print("--- the words ---")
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
pressed = []
saved_watch = tui.watch_keys
tui.watch_keys = lambda on_ctrl_o: (pressed.append(on_ctrl_o), lambda: None)[1]
config.SHOW_THINKING = False
try:
    answer, shown = run([{"thinking": "first I look at the file\nthen "},
                         lambda: pressed[0](),
                         {"thinking": "I change it\n"},
                         {"text": "Done.\n"},
                         lambda: pressed[0]()])
finally:
    tui.watch_keys = saved_watch
check("the thought so far is shown at once", "╭─ thinking" in shown
      and "first I look at the file" in shown, shown[:300])
check("and the rest of it live", "then I change it" in shown, shown[:300])
check("pressed again it is hidden", "thinking hidden" in shown and not config.SHOW_THINKING)

tui.typed_ahead = ""
toggles = []
tui._typed("ab\x7fc\x0f한글\x1b[A\r", lambda: toggles.append(1))
check("Ctrl+O is acted on, the rest is kept", toggles == [1] and tui.typed_ahead == "ac한글",
      repr(tui.typed_ahead))
check("and handed to the next prompt once", tui.take_typed_ahead() == "ac한글" and tui.typed_ahead == "")
check("no terminal, nothing watched", callable(tui.watch_keys(lambda: None)))

print()
if failures:
    print(f"{len(failures)} FAILURE(S): {failures}")
    sys.exit(1)
print("stream spinner checks passed")
