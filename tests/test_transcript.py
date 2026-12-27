"""Ctrl+O: the conversation expanded, and collapsed again - a toggle.

As a turn scrolls past, an argument is cut to 120 characters, a result to 600,
and thinking is hidden unless `SHOW_THINKING` is on - and none of the thinking
is kept in the conversation. What is checked: a turn is recorded whole as it
happens and in order, every turn of the conversation is kept, the record is
drawn in full or as it scrolled past, answers as markdown, a redraw records
nothing, `/clear` and a loaded session start it again, and Ctrl+O at the
prompt reaches the main loop with the half-typed line kept.
"""
import asyncio
import atexit
import inspect
import io
import os
import re
import shutil
import sys
import tempfile
tempfile.tempdir = tempfile.mkdtemp(prefix="transcript-run-")  # every temp path below lands here
atexit.register(shutil.rmtree, tempfile.tempdir, ignore_errors=True)

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ["AETHERIS_HOME"] = tempfile.mkdtemp(prefix="transcript-home-")

from aetheris import config          # noqa: E402
config.MCP_ENABLED = False
config.CHANNEL_ENABLED = False
config.GIT_AUTO_COMMIT = False
config.SHOW_THINKING = False

from aetheris import app, llm_client, promptkeys, providers, tools, transcript, tui  # noqa: E402

failures = []


def check(label, ok, extra=""):
    if not ok:
        failures.append(label)
    print(f"  [{'ok  ' if ok else 'FAIL'}] {label}{f'  {extra}' if extra else ''}")


def printed(function, *args):
    out, real = io.StringIO(), sys.stdout
    sys.stdout = out
    try:
        result = function(*args)
    finally:
        sys.stdout = real
    return result, re.sub(r"\x1b\[[0-9;]*[A-Za-z]", "", out.getvalue())


LONG = "\n".join(f"row {n} of a file the model wrote" for n in range(1, 61))
RESULT = "x" * 2000 + "THE END"


class Scripted(providers.Provider):
    name = "scripted"
    label = "Scripted"
    needs_key = False

    def __init__(self):
        super().__init__({"model": "s-1"})
        self.replies = [
            [{"thinking": "the file has to be written whole, " * 10},
             {"text": 'Writing it.\n<tool_call>{"name": "write_file", "arguments": '
                      '{"filepath": "out.txt"}}\n<content>\n' + LONG + "\n</content>\n"
                      "</tool_call>"}],
            [{"text": "Done."}],
        ]

    def ready(self):
        return ""

    async def stream(self, messages, max_tokens=None, tools=None):
        for chunk in (self.replies.pop(0) if self.replies else [{"text": "?"}]):
            yield chunk
        yield {"done": True, "prompt_tokens": 1, "completion_tokens": 1,
               "total_seconds": 0.0, "eval_seconds": 0.0}


print("--- a turn is recorded whole ---")
real_write = tools._handlers()["write_file"]
tools._handlers()["write_file"] = lambda filepath, content: RESULT
saved, providers._active = providers._active, Scripted()
messages = [{"role": "system", "content": "s"}, {"role": "user", "content": "write it"}]
transcript.start()
try:
    _, scrolled = printed(lambda: asyncio.run(llm_client.chat_turn(messages)))
finally:
    providers._active = saved
    tools._handlers()["write_file"] = real_write
kinds = [kind for kind, _, _ in transcript.entries()]
check("thinking, what was said, the call, its result, the answer - in that order",
      kinds == ["thinking", "answer", "call", "result", "answer"], str(kinds))
entries = transcript.entries()
check("the thinking is kept here though it was not shown and is not in the history",
      "written whole" in entries[0][2] and "written whole" not in scrolled
      and not any("written whole" in m["content"] for m in messages))
check("the call has every argument, however long",
      entries[2][1] == "write_file" and entries[2][2].get("content", "").strip() == LONG)
check("the result is all of it", entries[3][2] == RESULT)
check("what scrolled past was cut, and says Ctrl+O has the rest",
      "THE END" not in scrolled and "Ctrl+O" in scrolled, scrolled[-400:])

print("\n--- expanded, it is all there ---")
_, shown = printed(transcript.show, True)
check("the whole result", "THE END" in shown)
check("every row of the long argument", "row 60 of a file" in shown)
check("and the thinking", "written whole" in shown)
check("headed as expanded, with the key that collapses it",
      "expanded" in shown and "Ctrl+O collapses" in shown, shown[:200])

print("\n--- collapsed, it is as it scrolled past ---")
_, shown = printed(transcript.show, False)
check("the result cut again", "THE END" not in shown and "chars total" in shown)
check("the thinking a line that says it is there",
      "written whole" not in shown and "thought" in shown, shown[:300])
check("and how to expand it", "Ctrl+O expands" in shown)
check("drawing it recorded nothing", len(transcript.turns()) == 1,
      str(len(transcript.turns())))

print("\n--- every turn, not only the last ---")
transcript.start("and the next thing")
transcript.said("A **bold** answer with `code`.")
check("a new turn is added, not swapped in", len(transcript.turns()) == 2
      and transcript.turns()[0]["entries"], str(len(transcript.turns())))
check("entries() is what the turn that just ran did",
      transcript.entries() == [("answer", "", "A **bold** answer with `code`.")])
_, shown = printed(transcript.show, True)
check("both turns are drawn, each under the line that asked it",
      "THE END" in shown and "❯ and the next thing" in shown, shown[-300:])
check("and an answer is drawn as markdown, not as its asterisks",
      "bold" in shown and "**bold**" not in shown and "`code`" not in shown)

print("\n--- the toggle ---")
transcript.expanded = False
check("pressed once it expands", transcript.toggle() is True)
check("pressed again it collapses", transcript.toggle() is False)
transcript.toggle()
transcript.start("a new message")
check("a new turn is drawn the usual way, so the next press expands",
      transcript.expanded is False)

print("\n--- collapsing puts the screen back as it was ---")
from aetheris import screen     # noqa: E402
transcript.reset()
transcript.start("what does it print")
transcript.thought("a thought that live never showed")
transcript.said("hi bob")
screen.ledger.rows.clear()
live = ("  \033[1m❯\033[0m what does it print\n\n  ─ tokens: 10 in · 2 out\n\n"
        "  hi bob\n\n  ✎ session titled: Greeting\n")
screen.ledger.feed(live)
on_screen = [row.raw for row in screen.ledger.rows]


def press():
    out, real = io.StringIO(), sys.stdout
    sys.stdout = screen.Recorder(out)
    real_unmirrored = app.remote.unmirrored_stdout
    app.remote.unmirrored_stdout = lambda: sys.stdout
    try:
        app._toggle_transcript()
    finally:
        app.remote.unmirrored_stdout = real_unmirrored
        sys.stdout = real
    return out.getvalue()


expanded_view = press()
check("the first press draws it expanded",
      transcript.expanded and "a thought that live never showed" in expanded_view)
collapsed_view = press()
check("the second puts back the rows that were there, and only those",
      [row.raw for row in screen.ledger.rows] == on_screen
      and "a thought that live never showed" not in collapsed_view, collapsed_view)
check("token lines and the title line come back with them",
      "─ tokens: 10 in" in collapsed_view and "session titled" in collapsed_view)
check("no line that was not there: no 'thought' note, no footer",
      "✻ thought" not in collapsed_view and "Ctrl+O expands" not in collapsed_view)
press()
screen.ledger.feed("  ❯ the next question\n")
out, real = io.StringIO(), sys.stdout
sys.stdout = out
try:
    app._leave_expanded("the next question")
finally:
    sys.stdout = real
check("a message sent while expanded goes back to the screen as it was, "
      "with the line just typed under it",
      not transcript.expanded and [row.raw for row in screen.ledger.rows][:-1] == on_screen
      and "the next question" in screen.ledger.rows[-1].raw)
press()
app._leave_expanded(app.RESIZED)
check("a resize while expanded leaves the drawing to the resize redraw",
      not transcript.expanded and app._before_expanding is None)
check("and Ctrl+O's own prompt row is not recorded as a typed line",
      "promptkeys.Expand" in inspect.getsource(app._account_for_prompt))
screen.ledger.rows.clear()
transcript.reset()
transcript.start("a new message")

print("\n--- Ctrl+O on a screen with cut blocks: only they open ---")
transcript.reset()
screen.ledger.rows.clear()
transcript.start("run it")
screen.ledger.feed("  LOGO\n  ─ tokens: 10 in\n")
_real_stdout = sys.stdout
sys.stdout = screen.Recorder(io.StringIO())
try:
    tui._fmt_tool_result("run_cmd", "y" * 700 + "THE END")
finally:
    sys.stdout = _real_stdout
on_screen = [row.raw for row in screen.ledger.rows]
expanded_view = press()
check("expanding keeps the logo and token lines, and opens the cut result",
      "LOGO" in expanded_view and "─ tokens: 10 in" in expanded_view
      and "THE END" in expanded_view and "◆ expanded" not in expanded_view, expanded_view)
check("the toolbar says it is expanded", "Ctrl+O collapses" in app._toolbar())
press()
check("collapsing gives back exactly the rows from before",
      [row.raw for row in screen.ledger.rows] == on_screen)
check("the toolbar no longer says so", "Ctrl+O collapses" not in app._toolbar())
screen.ledger.rows.clear()
transcript.reset()
transcript.start("a new message")

print("\n--- a redraw records nothing; /clear and a loaded session start again ---")
before = len(transcript.turns())
with transcript.paused():
    printed(tui._fmt_tool_result, "run_cmd", "drawn again")
    printed(tui._fmt_tool_call, "run_cmd", {"command": "ls"})
check("formatters inside paused() add nothing",
      len(transcript.turns()) == before and not transcript.entries())
history = [{"role": "system", "content": "s"},
           {"role": "user", "content": "first question"},
           {"role": "assistant", "content": "first answer"},
           {"role": "user", "content": "second question"},
           {"role": "assistant", "content": "second answer"}]
printed(app._replay_session, history)
check("a resize redraw of the history adds nothing", len(transcript.turns()) == before)
transcript.reset()
check("reset() empties it", transcript.turns() == [] and transcript.expanded is False)
printed(app._replay_session, history, True)
check("a loaded session becomes the record, a turn per question",
      [t["prompt"] for t in transcript.turns()] == ["first question", "second question"]
      and transcript.turns()[1]["entries"] == [("answer", "", "second answer")],
      str(transcript.turns()))
transcript.reset()
_, shown = printed(transcript.show)
check("with nothing recorded it says so", "nothing to show yet" in shown, shown)
_, shown = printed(tui._fmt_tool_call, "read_file", {"filepath": "a" * 300})
check("an argument cut to fit says so", "Ctrl+O" in shown, shown)
transcript.reset()

print("\n--- hidden thinking leaves a line saying how long ---")
check("seconds when they are known",
      "thought for 3.2s · Ctrl+O shows it" in re.sub(r"\033\[[0-9;]*m", "", transcript.thought_note(3.24)))
check("longer ones in whole seconds, then minutes",
      "thought for 42s" in transcript.thought_note(42.4)
      and "thought for 1m 5s" in transcript.thought_note(65))
transcript.reset()
transcript.start("why")
transcript.thought("because\nof this", 2.5)
_, shown = printed(transcript.show, False)
check("the collapsed drawing says it the same way", "thought for 2.5s" in shown, shown)
transcript.reset()
check("the live reply prints it where the hidden reasoning was",
      "end_of_thought()" in inspect.getsource(llm_client.stream_reply)
      and "transcript.thought_note(think_seconds)" in inspect.getsource(llm_client.stream_reply))

print("\n--- saved with the session, and there again when it is loaded ---")
from aetheris import session as session_mod     # noqa: E402
config.SAVE_CHAT_HISTORY = True
transcript.reset()
transcript.start("read it")
transcript.thought("I should read the file first", 1.5)
transcript.call("read_file", {"filepath": "a.py"})
transcript.result("read_file", "x" * 2000 + " THE TAIL")
transcript.said("It is a file of x.")
history = [{"role": "system", "content": "s"}, {"role": "user", "content": "read it"},
           {"role": "assistant", "content": "It is a file of x."}]
sid = session_mod.save_session(history, None)
saved = session_mod.load_session(sid)
check("the session file keeps the record, thinking and the whole result",
      isinstance(saved, dict) and "THE TAIL" in str(saved.get("transcript"))
      and "read the file first" in str(saved.get("transcript")))
transcript.reset()
messages = app._adopt_session(saved)
check("loading it brings the record back",
      [kind for kind, _, _ in transcript.entries()] == ["thinking", "call", "result", "answer"],
      str(transcript.entries()))
_, shown = printed(transcript.show, True)
check("so Ctrl+O shows the thinking and the whole result again",
      "read the file first" in shown and "THE TAIL" in shown)
_, shown = printed(app._draw_loaded, messages)
check("and the loaded session is drawn from it - the tool call too, and the "
      "thought line", "read_file" in shown and "thought for 1.5s" in shown, shown[-400:])
transcript.reset()
old_style = {"messages": history, "title": ""}
messages = app._adopt_session(old_style)
printed(app._draw_loaded, messages)
check("a session saved before there was a record still becomes one",
      [t["prompt"] for t in transcript.turns()] == ["read it"])
check("a record that is not one is ignored, not trusted",
      transcript.restore({"turns": "nope"}) is False
      and transcript.restore({"turns": [{"prompt": "p", "entries": [["bogus", "", "x"]]}]})
      and transcript.entries() == [])
transcript.reset()
config.SAVE_CHAT_HISTORY = False

print("\n--- from the key to the main loop ---")
if config.PROMPT_TOOLKIT_AVAILABLE:
    binding = next(b for b in promptkeys.bindings().bindings if b.keys[0] == "c-o")

    class Event:
        class current_buffer:
            text = "half a ques"

        class app:
            result = None

            @classmethod
            def exit(cls, result=None):
                cls.result = result

    binding.handler(Event)
    check("Ctrl+O closes the prompt with the line as it stood",
          isinstance(Event.app.result, promptkeys.Expand)
          and Event.app.result == "half a ques")


async def closed_by_ctrl_o(session_pt, message, kept):
    return promptkeys.Expand("half a ques")


real_prompt = app._prompt
app._prompt = closed_by_ctrl_o
try:
    app._kept_typing = ""
    came_back = asyncio.run(app._typed_or_remote(None, ""))
finally:
    app._prompt = real_prompt
check("which the main loop is handed as EXPANDED", came_back is app.EXPANDED)
check("with the half-typed line kept for the prompt that opens next",
      app._kept_typing == "half a ques")
app._kept_typing = ""
source = inspect.getsource(app.main)
check("the main loop toggles the view and opens the prompt again",
      "if user_input is EXPANDED:\n            _toggle_transcript()\n            continue" in source)
whole = inspect.getsource(app)
paired = len(re.findall(r"config\.next_turn\(\)\n\s*transcript\.start\(", whole))
check("every turn starts a turn of the record",
      whole.count("config.next_turn()") == paired, f"{whole.count('config.next_turn()')} vs {paired}")
check("/clear empties it", "transcript.reset()" in inspect.getsource(app._cmd_clear))
check("loading a session draws it from its record, or seeds one",
      "_draw_loaded(" in inspect.getsource(app._cmd_load) and "_draw_loaded(" in source
      and "record=not transcript.turns()" in inspect.getsource(app._draw_loaded))
check("Ctrl+O is in /help all", any(key == "Ctrl+O" for key, _ in tui.KEYS))


print("\n--- which entry each row shows ---")
transcript.reset()
transcript.start("q")
ref = transcript.result("run_cmd", "x" * 700)
check("an entry's ref is (turn, index)", ref == (0, 0), str(ref))
check("the next one in the turn counts on", transcript.call("ls", {}) == (0, 1))
with transcript.paused():
    check("paused records nothing and gives no ref", transcript.result("a", "b") is None)
check("cut is decided as the formatters cut",
      transcript.is_cut("result", "r", "x" * 601)
      and not transcript.is_cut("result", "r", "short")
      and transcript.is_cut("shell", "ls", "\n".join(["l"] * 6))
      and not transcript.is_cut("shell", "ls", "l\nl")
      and transcript.is_cut("call", "read_file", {"filepath": "p" * 121})
      and not transcript.is_cut("call", "read_file", {"filepath": "p"})
      and transcript.is_cut("call", "write_file", {"filepath": "a", "content": "b"})
      and transcript.is_cut("thinking", "", "why"))
config.SHOW_THINKING = True
check("a thought shown in full is not cut", not transcript.is_cut("thinking", "", "why"))
config.SHOW_THINKING = False
from aetheris import screen     # noqa: E402
screen.ledger.rows.clear()
mark = screen.written()
screen.ledger.feed("a\nb\n")
screen.tag(mark, (0, 0))
screen.ledger.feed("c\n")
check("tag marks the rows printed since the mark, and only those",
      [r.ref for r in screen.ledger.rows] == [(0, 0), (0, 0), None])
check("a Row made without a ref has none", screen.Row("x", "", False, None).ref is None)
rows = screen.rows_of(lambda: print("off screen"))
check("rows_of renders without touching the ledger or the terminal",
      [r.plain for r in rows] == ["off screen"] and len(screen.ledger.rows) == 3)
screen.ledger.rows.clear()
transcript.reset()

print("\n--- expanding swaps only the cut blocks ---")


def recorded(function, *args):
    """Print as the live screen does: through the recorder, into the ledger."""
    out, real = io.StringIO(), sys.stdout
    sys.stdout = screen.Recorder(out)
    try:
        return function(*args)
    finally:
        sys.stdout = real


transcript.reset()
screen.ledger.rows.clear()
transcript.start("q")
screen.ledger.feed("  LOGO\n  ─ tokens: 10 in\n")
recorded(tui._fmt_tool_call, "read_file", {"filepath": "p" * 300})
recorded(tui._fmt_tool_result, "run_cmd", "y" * 700 + "THE END")
recorded(tui._fmt_tool_result, "read_file", "short")
before = screen.snapshot()
after = transcript.expand(before)


def untagged(rows):
    return [(r.raw, r.kind, r.soft, r.glue) for r in rows if r.ref is None]


check("rows outside cut blocks are unchanged", after is not None
      and untagged(after) == untagged(before))
check("the cut result is whole", any("THE END" in r.plain for r in after or []))
check("the cut argument is whole",
      "p" * 300 in "".join(r.plain.strip(" │├─") for r in after or []))
check("an uncut result is left untagged and untouched",
      not [r for r in before if "short" in r.plain and r.ref]
      and [r.raw for r in before if "short" in r.plain]
      == [r.raw for r in after or [] if "short" in r.plain])
check("the swapped-in rows still name their entry, so a second expand finds nothing new",
      all(r.ref for r in after or [] if "THE END" in r.plain))
check("nothing tagged: expand says so",
      transcript.expand([screen.Row("x", "", False, None)]) is None)

lines = "\n".join(f"line {n}" for n in range(9))
screen.ledger.rows.clear()
shell_ref = transcript.shell("ls", lines)
with transcript.paused():
    recorded(tui._fmt_tool_result, "ls", lines, tui.SHELL_LINES, shell_ref)
opened = transcript.expand(screen.snapshot()) or []
check("a shell result expands once, with no second $ header",
      not any(r.plain.lstrip().startswith("$ ") for r in opened)
      and any("line 8" in r.plain for r in opened), str([r.plain for r in opened]))

screen.ledger.rows.clear()
transcript.start("why")
thought_ref = transcript.thought("because of a reason\nand another", 2.0)
recorded(transcript._draw, "thinking", "2.0", "because of a reason\nand another", False,
         thought_ref)
opened = transcript.expand(screen.snapshot()) or []
check("a folded thought opens into rows that are a thought, for selecting",
      any("and another" in r.plain and r.kind == "thinking" for r in opened),
      str([(r.plain, r.kind) for r in opened]))

screen.ledger.rows.clear()
ref = transcript.result("run_cmd", "z" * 700)
recorded(tui._fmt_tool_result, "run_cmd", "z" * 700)
transcript._dropped += 50       # as if its turn had been let go of
gone = screen.snapshot()
check("a run whose turn was dropped is left as it is",
      [r.raw for r in transcript.expand(gone) or gone] == [r.raw for r in gone])
transcript._dropped -= 50
screen.ledger.rows.clear()
transcript.reset()
tools._handlers()["write_file"] = lambda filepath, content: RESULT
saved, providers._active = providers._active, Scripted()
transcript.start("write it")
try:
    recorded(lambda: asyncio.run(llm_client.chat_turn(
        [{"role": "system", "content": "s"}, {"role": "user", "content": "write it"}])))
finally:
    providers._active = saved
    tools._handlers()["write_file"] = real_write
live = screen.snapshot()
opened = transcript.expand(live) or []
check("live: the folded thought opens where its line was, as a thought",
      any("written whole" in r.plain and r.kind == "thinking" for r in opened)
      and not any("written whole" in r.plain for r in live),
      str([r.plain for r in live][:8]))
check("live: the write_file call and its long result open too",
      any("row 60 of a file" in r.plain for r in opened)
      and any("THE END" in r.plain for r in opened))
check("live: the answer rows are untouched", [r.raw for r in live if "Done." in r.plain]
      == [r.raw for r in opened if "Done." in r.plain] != [])
screen.ledger.rows.clear()
transcript.reset()
loaded = [{"role": "system", "content": "s"},
          {"role": "user", "content": "[Shell] $ ls\n" + lines}]
recorded(app._replay_session, loaded, True)
opened = transcript.expand(screen.snapshot()) or []
check("a loaded session's !command output opens too",
      any("line 8" in r.plain for r in opened), str([r.plain for r in screen.snapshot()]))
screen.ledger.rows.clear()
transcript.reset()

print("\n--- what a hook said ---")
from aetheris import hooks  # noqa: E402


def hook_said(*notes, messages=()):
    said = hooks.Outcome()
    said.notes += notes
    said.messages += messages
    screen.ledger.rows.clear()
    recorded(hooks.say, said)
    return [r.plain.rstrip() for r in screen.snapshot()]


NOTE = "\u2601 Cloud Sync: off\n\n\x1b[36mDec 18, 2026\x1b[0m\n  #2616 login \x1b]0;t\x07required"
rows = hook_said(("claude-mem", NOTE))
check("a long note is one row that says how much more there is", len(rows) == 1
      and rows[0].startswith("  \u25c6 claude-mem  \u2601  Cloud Sync: off")
      and rows[0].endswith("\u2026 +2 lines (Ctrl+O)"), str(rows))
opened = transcript.expand(screen.snapshot()) or []
plain = [r.plain.rstrip() for r in opened]
check("Ctrl+O has the whole of it", any("Dec 18, 2026" in r for r in plain)
      and any("#2616 login" in r for r in plain), str(plain))
check("and no row of it starts at the left edge", all(not r or r.startswith("  ") for r in plain), str(plain))
check("opened, it has its own colours; folded, it has none",
      any("\x1b[36mDec 18, 2026" in r.raw for r in opened)
      and not any("\x1b[36m" in r.raw for r in screen.snapshot()), str([r.raw for r in opened]))
opened = transcript.expand([r for r in (hook_said(("m", "one\n\x1b[2J\x1b[5A\x1b[35mtwo " + "word " * 60
                                                   + "\nthree\x1b[0m\nfour\x1b]0;t\x07")), screen.snapshot())[1]]) or []
raws = [r.raw for r in opened if r.plain.strip()]
check("a colour goes on over a wrapped row and the next line, until it is ended",
      len(raws) > 5 and all("\x1b[35m" in r for r in raws[2:-1]) and "\x1b[35m" not in raws[1] + raws[-1], str(raws))
rows = tui._hook_rows("\x1b[35mone\x1b[00m\ntwo\n\x1b[1m\x1b[0;36mthree\nfour", colours=True)
check("a reset spelled another way ends the colour, and one that starts a new one keeps only that",
      rows[1] == "two" and rows[3] == "\x1b[0;36mfour", str(rows))
check("a window title a hook sets is dropped whole, not left as text",
      raws[-1].count("four") == 1 and "0;t" not in raws[-1], raws[-1])
check("nothing but colours reaches the terminal",
      not any(bad in r for r in raws for bad in ("\x1b[2J", "\x1b[5A", "\x1b]", "\x07")), str(raws))
check("it is no turn of the conversation", transcript.turns() == [])
real_restore, screen.restore = screen.restore, lambda rows, out: put.append(rows)
put = []
_, said = printed(app._toggle_transcript)
_, again = printed(app._toggle_transcript)
screen.restore = real_restore
check("Ctrl+O opens it before there is any turn, and folds it again",
      "nothing to show" not in said + again and len(put) == 2 and len(put[0]) > len(put[1]) == 1
      and not transcript.expanded, repr((said, again, [len(p) for p in put])))
rows = hook_said(("claude-mem", "all good"))
check("a short note is shown whole, with nothing to open",
      rows == ["  \u25c6 claude-mem  all good"] and transcript.expand(screen.snapshot()) is None, str(rows))
rows = hook_said(("claude-mem", "\ud55c" * 300))
check("one long line is cut to the terminal", len(rows) == 1 and rows[0].endswith("\u2026 (Ctrl+O)"), str(rows))
real_tw, config.tw = config.tw, lambda: 60
rows = hook_said(("a-plugin-with-a-very-long-name-that-never-ends", "one two three four five\nsix"))
config.tw = real_tw
check("on a narrow terminal a long name leaves room for what is said",
      len(rows) == 1 and "one" in rows[0] and rows[0].endswith("(Ctrl+O)") and len(rows[0]) <= 60, str(rows))
rows = hook_said(messages=["Stop hook x exited 1: one\n\ntwo"])
check("a failure keeps its warning and every row is indented",
      rows[0].startswith("  \u26a0  Stop hook x") and all(not r or r.startswith("  ") for r in rows)
      and rows[-1].strip() == "two", str(rows))
screen.ledger.rows.clear()
transcript.reset()

print()
if failures:
    print(f"{len(failures)} FAILURE(S): {failures}")
    sys.exit(1)
print("transcript checks passed")
