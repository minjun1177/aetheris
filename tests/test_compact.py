"""`/compact`: the conversation summarised when the person asks, not only when full.

The summary goes into the system prompt, the last exchange stays as it was, a
focus reaches the summariser, and a summary already there is summarised along
with the rest rather than thrown away.
"""
import asyncio
import atexit
import contextlib
import io
import os
import re
import shutil
import sys
import tempfile
tempfile.tempdir = tempfile.mkdtemp(prefix="compact-run-")  # every temp path below lands here
atexit.register(shutil.rmtree, tempfile.tempdir, ignore_errors=True)

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ["AETHERIS_HOME"] = tempfile.mkdtemp(prefix="compact-home-")
from aetheris import config
config.SAVE_CHAT_HISTORY = False

from aetheris import app, context, providers   # noqa: E402

failures = []


def check(label, ok, extra=""):
    if not ok:
        failures.append(label)
    print(f"  [{'ok  ' if ok else 'FAIL'}] {label}{f'  {extra}' if extra else ''}")


asked = []
reply = {"text": "SUMMARY-ONE"}


async def fake_complete(messages, max_tokens):
    asked.append(messages[0]["content"])
    return reply["text"]


providers.complete = fake_complete


def conversation():
    return [
        {"role": "system", "content": "You are a helper."},
        {"role": "user", "content": "first question about parsers"},
        {"role": "assistant", "content": "first answer"},
        {"role": "user", "content": "[Tool Result for 'read_file']:\n1:abc|x = 1"},
        {"role": "assistant", "content": "read it"},
        {"role": "user", "content": "second question"},
        {"role": "assistant", "content": "second answer"},
        {"role": "user", "content": "the latest question"},
        {"role": "assistant", "content": "the latest answer"},
    ]


def run(coroutine):
    with contextlib.redirect_stdout(io.StringIO()):
        return asyncio.run(coroutine)


print("--- the conversation goes into a summary ---")
messages = conversation()
done = run(context.compact(messages))
check("it reports what it did", done is not None and done["pairs"] == 3
      and done["kept"] == 1, str(done))
check("the summary is in the system prompt",
      "<SUMMARY>\nSUMMARY-ONE\n</SUMMARY>" in messages[0]["content"], messages[0]["content"])
check("the system prompt itself is still there", messages[0]["content"].startswith("You are a helper."))
check("the last exchange is kept as it was",
      [m["content"] for m in messages[1:]] == ["the latest question", "the latest answer"],
      str(messages[1:]))
check("and the estimate went down", done["after"] < done["before"], str(done))
check("the summariser saw the whole conversation",
      "first question about parsers" in asked[-1] and "the latest answer" in asked[-1])

print("\n--- a focus reaches the summariser ---")
messages = conversation()
run(context.compact(messages, focus="the parser bug in lexer.py"))
check("the focus is in what the summariser is asked",
      "the parser bug in lexer.py" in asked[-1], asked[-1][-300:])

print("\n--- a second compaction keeps the first ---")
reply["text"] = "SUMMARY-TWO"
messages[1:] = conversation()[1:]
run(context.compact(messages))
check("the earlier summary is given to the summariser", "SUMMARY-ONE" in asked[-1])
check("and replaced by the new one, once",
      messages[0]["content"].count("<SUMMARY>") == 1 and "SUMMARY-TWO" in messages[0]["content"])

print("\n--- nothing to do, or a failed summary, changes nothing ---")
empty = [{"role": "system", "content": "sys"}]
check("an empty conversation is not compacted", run(context.compact(empty)) is None)
reply["text"] = ""
messages = conversation()
before = [dict(m) for m in messages]
check("a summary that failed reports None", run(context.compact(messages)) is None)
check("and leaves the conversation alone", messages == before)
reply["text"] = "S"
one = conversation()[:3]
done = run(context.compact(one))
check("a single exchange is summarised, not kept twice",
      done is not None and done["kept"] == 0 and len(one) == 1, str(one))

print("\n--- /compact is a command ---")
reply["text"] = "FROM-THE-COMMAND"


class Chat:
    pass


chat = Chat()
chat.messages, chat.session_id = conversation(), None
out = io.StringIO()
with contextlib.redirect_stdout(out):
    outcome = asyncio.run(app._cmd_compact(chat, "/compact keep the API names", "/compact keep the api names"))
check("it is handled", outcome is app._HANDLED)
check("the focus is what was typed after it", "keep the API names" in asked[-1])
check("and it says what it did", "Compacted" in out.getvalue(), out.getvalue()[-200:])
check("the summary is in place", "FROM-THE-COMMAND" in chat.messages[0]["content"])

print("\n--- a long turn is kept inside the window between its own requests ---")
import tempfile
from aetheris import channel, llm_client, subagent, tools

TASK = "Read every file, then tell me the release date in the first one."


class Reader(providers.Provider):
    """Reads `count` files, one a request, then answers. Keeps what it was sent.
    The summary is `fake_complete`'s, above."""
    name, label, needs_key = "reader", "Reader", False

    def __init__(self, count):
        super().__init__({"model": "reader-1"})
        self.left, self.sent = count, []

    def ready(self, ask=True):
        return ""

    async def stream(self, messages, max_tokens=None, tools=None):
        self.sent.append([dict(m) for m in messages])
        if self.left:
            self.left -= 1
            yield {"text": '<tool_call>{"name": "read_file", "arguments": {"filepath": "big%d.txt"}}'
                           '</tool_call>' % self.left}
        else:
            yield {"text": "The date is 2026-12-24."}
        yield {"done": True}


was = (providers._active, config.NUM_CTX, os.getcwd(), context._correction, config.MAX_TOOL_CALLS,
       config.CHANNEL_ENABLED, config.LINT_ON_EDIT)
os.chdir(tempfile.mkdtemp(prefix="compact-turn-"))
for number in range(12):
    with open(f"big{number}.txt", "w", encoding="utf-8") as handle:
        handle.write("".join(f"line {n} of file {number}, nothing of interest here\n" for n in range(900)))


def size(messages):
    return int(sum(len(m["content"]) for m in messages) / 4)


def long_turn(count, window, summary="SUMMARY: the date is 2026-12-24."):
    config.NUM_CTX, config.MAX_TOOL_CALLS, config.CHANNEL_ENABLED = window, 0, False
    context._correction = None
    asked.clear()
    reply["text"] = summary
    reader = providers._active = Reader(count)
    talk = [{"role": "system", "content": "You are a harness."},
            {"role": "user", "content": "an earlier question"},
            {"role": "assistant", "content": "an earlier answer"},
            {"role": "user", "content": TASK}]
    with contextlib.redirect_stdout(io.StringIO()):
        said = asyncio.run(llm_client.chat_turn(talk))
    return reader, talk, said


try:
    reader, talk, said = long_turn(8, 32768)
    biggest = max(size(sent) for sent in reader.sent)
    check("every request fits the window", biggest <= 32768 * 0.85, f"{[size(s) for s in reader.sent]}")
    check("the request itself is in every one of them",
          all(any(m["content"] == TASK for m in sent) for sent in reader.sent))
    check("the newest result is whole while older ones can give way",
          "line 899 of file 0," in reader.sent[-1][-1]["content"]
          and "omitted from the middle" not in reader.sent[-1][-1]["content"])
    check("nothing is summarised while cutting is enough", not asked)
    check("and the turn ends with its answer", said == "The date is 2026-12-24.", said)

    reader, talk, said = long_turn(12, 8192)
    check("a small window: every request still fits", max(size(s) for s in reader.sent) <= 8192 * 0.85,
          f"{[size(s) for s in reader.sent]}")
    check("and still holds the request", all(any(m["content"] == TASK for m in s) for s in reader.sent))

    # Many small results: nothing to cut out of them, so the middle is summed up.
    for number in range(34):
        with open(f"big{number}.txt", "w", encoding="utf-8") as handle:
            handle.write(f"file {number}: " + "word " * 170)
    reader, talk, said = long_turn(34, 8192)
    check("when cutting is not enough the earlier part is summarised", bool(asked),
          f"{[size(s) for s in reader.sent]}")
    check("the request and the newest result outlive that",
          all(any(m["content"] == TASK for m in s) for s in reader.sent)
          and "file 0:" in reader.sent[-1][-1]["content"])
    check("and the summary is in front of the model", "2026-12-24" in reader.sent[-1][0]["content"])
    check("every request fits", max(size(s) for s in reader.sent) <= 8192 * 0.85,
          f"{[size(s) for s in reader.sent]}")
    reader, talk, said = long_turn(34, 8192, summary="")
    check("a summary that fails does not end the turn", said == "The date is 2026-12-24.", said)

    # The parts of a turn, put together by hand.
    def told(text):
        return {"role": "user", "content": text}

    def step(result, name="read_file", said="<tool_call>{}</tool_call>"):
        return [{"role": "assistant", "content": said}, told(f"[Tool Result for '{name}']:\n{result}")]

    config.NUM_CTX, reply["text"] = 8192, "SUMMARY"
    budget = context._get_ctx_budget()

    def fitted(talk, began):
        asked.clear()
        context._correction = None
        with contextlib.redirect_stdout(io.StringIO()):
            return asyncio.run(context.fit_turn(talk, began))

    talk = [told("s"), told("do")] + step("A" * 30000)
    talk[0]["role"] = "system"
    whole = len(talk[3]["content"])
    for _ in range(6):
        context.trim_to_fit(talk)
        talk += step("B" * 3500)
    left = talk[3]["content"]
    count = [int(n) for n in re.findall(r"\[(\d+) chars omitted", left)]
    shown = len(re.sub(r"\n\.\.\.\[\d+ chars omitted from the middle\]\.\.\.\n", "", left))
    check("cut again and again, a result still says how much of it is gone",
          len(count) == 1 and shown < 5000 and count[0] + shown == whole, f"{count} {shown} {whole}")

    long_reply = "y" * (budget * 4)
    system = {"role": "system", "content": "s"}
    for label, before, during in (
            ("a Stop hook's turn", [told("Refactor foo.py but NEVER touch bar.py"),
                                    {"role": "assistant", "content": "done"},
                                    told("[Hook] A Stop hook says: run tests")], []),
            ("a stage of deepthink", [told("Refactor foo.py but NEVER touch bar.py")] + step("ok")
             + [told("[Deepthink 3/6 - implement]\nBuild it.")], []),
            ("a message sent during the turn", [told("Refactor foo.py")],
             [told("STOP - NEVER touch bar.py")])):
        talk = [system.copy()] + before
        began = len(talk)
        header = talk[-1]["content"]
        talk += step("t") + during + step("z", said=long_reply) + step("q")
        began = fitted(talk, began)
        held = [m["content"] for m in talk[1:began]]
        check(f"{label}: what the person asked for stays as they said it",
              bool(asked) and any("NEVER touch bar.py" in text for text in held) and header in held, str(held))
        check("the results are not taken for something they said", not any("Tool Result" in t for t in held))
        talk += step("z", said=long_reply) + step("q")
        began = fitted(talk, began)
        check("nor is it gone the second time",
              bool(asked) and any("NEVER touch bar.py" in m["content"] for m in talk[1:began]))

    talk, began, requests = [system.copy(), told("review: " + "x" * (budget * 4))] + step("r"), 2, 0
    for _ in range(5):
        began = fitted(talk, began)
        requests += len(asked)
        talk += step("r")
    check("a request too large for the window is not summed up again at every step", requests == 0, str(requests))

    for number in range(12):
        with open(f"big{number}.txt", "w", encoding="utf-8") as handle:
            handle.write("".join(f"line {n} of file {number}\n" for n in range(1500)))
    config.NUM_CTX, context._correction = 32768, None
    reader = providers._active = Reader(8)
    with contextlib.redirect_stdout(io.StringIO()):
        said = asyncio.run(subagent._work(TASK, "", 1))
    check("a sub-agent's own turns are kept inside it too",
          max(size(s) for s in reader.sent) <= 32768 * 0.85 and TASK in reader.sent[-1][1]["content"],
          f"{[size(s) for s in reader.sent]}")
finally:
    (providers._active, config.NUM_CTX, _, context._correction, config.MAX_TOOL_CALLS,
     config.CHANNEL_ENABLED, config.LINT_ON_EDIT) = was
    os.chdir(was[2])

print()
if failures:
    print(f"{len(failures)} FAILURE(S): {failures}")
    sys.exit(1)
print("compact checks passed")
