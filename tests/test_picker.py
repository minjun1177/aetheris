"""The question picker behind `get_user_input`, the way Claude Code asks.

- **The state.** `picker.Picker` takes key names and nothing else: arrows and
  digits choose, the last row is Other and is typed into in place, a
  multi-choice question toggles, several questions are tabs ending in a
  Submit tab that will not submit an unanswered question.
- **The drawing.** `picker.render` fits the terminal: no row wider than it,
  wide characters counted as two, and the cursor row always on screen.
- **The run.** `picker.run` is a prompt_toolkit application, driven here
  through a pipe.
- **The tool.** `get_user_input` takes options as `{label, description}` or
  plain strings, asks with the picker where it can, and falls back to the
  numbered questions where it cannot - a pipe, a phone, no prompt_toolkit.

Run:  python tests/test_picker.py
"""
import atexit
import os
import shutil
import sys
import tempfile
tempfile.tempdir = tempfile.mkdtemp(prefix="picker-run-")  # every temp path below lands here
atexit.register(shutil.rmtree, tempfile.tempdir, ignore_errors=True)

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("AETHERIS_HOME", tempfile.mkdtemp(prefix="picker-home-"))

from aetheris import picker  # noqa: E402

failures = []


def check(label, ok, extra=""):
    if not ok:
        failures.append(label)
    print(f"  [{'ok  ' if ok else 'FAIL'}] {label}{f'  {extra}' if extra else ''}")


def question(header="Q1", labels=("A", "B", "C"), multi=False):
    return {"question": f"Pick for {header}?", "header": header, "multi": multi,
            "options": [{"label": label, "description": f"about {label}"} for label in labels]}


def pressed(questions, *keys):
    p = picker.Picker(questions)
    for key in keys:
        p.press(key)
    return p


print("--- one question ---")
p = pressed([question()], "down", "enter")
check("down and Enter choose the second option", p.done and p.answers() == ["B"], p.answers())
p = pressed([question()], "2")
check("a digit chooses directly", p.done and p.answers() == ["B"], p.answers())
p = pressed([question()], "up", "up")
check("up at the top stays there", p.cursor == 0 and not p.done)
p = pressed([question()], *["down"] * 9)
check("down stops at Other, the last row", p.cursor == 3, p.cursor)

print("\n--- Other is typed into in place ---")
p = pressed([question()], "down", "down", "down", "h", "i", "backspace", "!", "enter")
check("text typed on Other is the answer", p.done and p.answers() == ["h!"], p.answers())
p = pressed([question()], "down", "down", "down", "4", "2", "enter")
check("digits on Other are text, not choices", p.done and p.answers() == ["42"], p.answers())
p = pressed([question()], "down", "down", "down", "enter")
check("an empty Other is not an answer", not p.done and p.error, p.error)
p = pressed([question()], "4")
check("the Other row's digit moves there rather than answering", not p.done and p.cursor == 3)

print("\n--- multiple choice ---")
p = pressed([question(multi=True)], "space", "down", "enter")
check("space and Enter both toggle", not p.done and p.checked[0] == {0, 1}, p.checked)
p.press("tab")
check("and tab moves on, which with one question submits",
      p.done and p.answers() == ["A, B"], p.answers())
p = pressed([question(multi=True)], "down", "space", "up", "space", "down", "space", "right")
check("toggling again unchecks; labels in option order", p.answers() == ["A"], p.answers())
p = pressed([question(multi=True)], "down", "down", "down", "x", "y", "space", "right")
check("space on Other is text, and the answer is trimmed", p.answers() == ["xy"], p.answers())
p = pressed([question(multi=True)], "space", "down", "down", "down", "z", "right")
check("Other's text joins the checked ones", p.answers() == ["A, z"], p.answers())
p = pressed([question(multi=True)], "right")
check("nothing checked is no answer", not p.done and p.error, p.error)

print("\n--- several questions are tabs ---")
two = [question("Database"), question("Auth", ("OAuth", "Key"))]
p = pressed(two, "down", "enter")
check("choosing moves to the next tab", p.tab == 1 and not p.done, p.tab)
p.press("left")
check("left goes back with the answer kept and highlighted",
      p.tab == 0 and p.cursor == 1 and p.answers()[0] == "B", (p.tab, p.cursor))
p = pressed(two, "down", "enter", "right")
check("right from the last question is the Submit tab", p.tab == 2, p.tab)
p.press("enter")
check("Submit with a question unanswered is refused, naming it",
      not p.done and "Auth" in p.error, p.error)
p = pressed(two, "enter", "2", "enter")
check("after answering both, Submit submits", p.done and not p.cancelled
      and p.answers() == ["A", "Key"], p.answers())
p = pressed(two, "enter", "enter", "down", "enter")
check("Cancel on the Submit tab cancels", p.done and p.cancelled)
p = pressed(two, "s-tab")
check("shift+tab at the first tab stays there", p.tab == 0)

print("\n--- Esc ---")
p = pressed(two, "down", "escape")
check("Esc cancels the whole set", p.done and p.cancelled)

print("\n--- the drawing ---")
from prompt_toolkit.utils import get_cwidth  # noqa: E402


def lines(fragments):
    return "".join(text for _style, text in fragments).split("\n")


shown = lines(picker.render(pressed(two), 80, 40))
check("the tab row names each question and Submit",
      "Database" in shown[0] and "Auth" in shown[0] and "Submit" in shown[0], shown[0])
cursor_at = next((i for i, line in enumerate(shown) if "❯" in line), -1)
check("the cursor row is marked", cursor_at >= 0 and "A" in shown[cursor_at], shown)
check("with its description on the row under it", "about A" in shown[cursor_at + 1], shown)
check("the Other row is there", any("Other" in line for line in shown))
wide = [question("넓은", ("아주 긴 한국어 선택지 이름이 여기 있습니다 " * 3, "B"))]
shown = lines(picker.render(picker.Picker(wide), 30, 40))
check("no row is wider than the terminal, counting wide characters",
      max(get_cwidth(line) for line in shown) <= 30, [get_cwidth(line) for line in shown])
p = pressed([question()], "down", "down")
shown = lines(picker.render(p, 80, 8))
check("a short terminal keeps the cursor row on screen",
      len(shown) <= 8 and any("❯" in line and "C" in line for line in shown), shown)
shown = lines(picker.render(pressed(two, "enter", "right"), 80, 40))
check("the Submit tab lists each answer and the missing one",
      any("Database" in line and "A" in line for line in shown)
      and any("Auth" in line and "not answered" in line for line in shown), shown)

shown = lines(picker.render(pressed([question()]), 80, 40))
check("the hint offers Ctrl+C first: Esc waits half a second for an arrow's bytes",
      "Ctrl+C/Esc cancel" in shown[-1], shown[-1])

shown = lines(picker.render(picker.Picker([question("One", multi=True), question("Two")]), 60, 40))
check("on a narrow terminal the busiest hint still says how to cancel",
      "Ctrl+C/Esc cancel" in shown[-1], shown[-1])

print("\n--- a checklist ends in Approve, not Other ---")


def checklist(labels=("A", "B", "C")):
    return [{"question": "Use these?", "header": "Trust", "multi": True, "confirm": "Approve",
             "options": [{"label": label, "description": ""} for label in labels]}]


p = pressed(checklist(), "space", "down", "down", "space", "down", "enter")
check("space toggles, Enter on Approve ends it", p.done and not p.cancelled
      and p.checked[0] == {0, 2}, p.checked)
p = pressed(checklist(), "down", "down", "down", "enter")
check("Approve with nothing checked asks to be sure first", not p.done and "Nothing is checked" in p.error,
      p.error)
p = pressed(checklist(), "down", "down", "down", "enter", "enter")
check("and is an answer on the second Enter", p.done and p.checked[0] == set(), p.error)
p = pressed(checklist(), "tab", "tab", "right", "space")
check("Tab and right move down the list, they do not submit it",
      not p.done and p.cursor == 3 and p.checked[0] == set(), f"{p.cursor} {p.done}")
p = pressed(checklist(), "down", "down", "s-tab", "left", "space")
check("Shift+Tab and left move up", not p.done and p.checked[0] == {0}, p.checked)
p = pressed(checklist(), "a")
check("a checks every row", p.checked[0] == {0, 1, 2} and not p.done, p.checked)
p = pressed(checklist(), "a", "a")
check("and a again clears them", p.checked[0] == set(), p.checked)
p = pressed(checklist(), "space", "down", "down", "down", "x", "enter")
check("typing on Approve adds nothing", p.done and p.other[0] == "", p.other)
shown = "".join(text for _, text in picker.render(pressed(checklist()), 80, 20))
check("the last row says Approve", "Approve" in shown and picker.OTHER not in shown, shown)

long_command = "npx -y some-server --token-file /very/long/path/" + "x" * 120 + " --tail-end"
detailed = checklist()
detailed[0]["options"][1]["details"] = [f"runs: {long_command}"]
shown = lines(picker.render(pressed(detailed), 60, 40))
check("a row's details are hidden until asked for", "tail-end" not in "".join(shown))
check("and the keys line says how", "v full" in "".join(lines(picker.render(pressed(detailed), 100, 40))))
p = pressed(detailed, "down", "v")
shown = lines(picker.render(p, 60, 40))
check("v shows them whole, wrapped to the width",
      "".join(s.strip() for s in shown).count("tail-end") == 1
      and max(len(s) for s in shown) <= 60, "\n".join(shown))
check("and checks nothing", p.checked[0] == set(), p.checked)
p = pressed(detailed, "down", "v", "v")
check("v again hides them", "tail-end" not in "".join(lines(picker.render(p, 60, 40))))
p = pressed(detailed, "v")
check("a row without details has nothing to open", p.expanded == set(), p.expanded)

print("\n--- tabs to look through (/plugin) ---")


def tabs_state(*keys):
    state = picker.Picker([dict(question("One", ("alpha", "beta", "gamma")), plain=True),
                           dict(question("Two", ("delta", "epsilon")), plain=True)], tabs=True)
    for key in keys:
        state.press(key)
    return state


p = tabs_state("down", "enter")
check("Enter picks the row and ends it", p.done and not p.cancelled and p.chosen[0] == 1)
p = tabs_state("e", "t", "enter")
check("typing searches the tab; Enter picks what is left, by its place in the list",
      p.visible() == [1] and p.chosen[0] == 1, str(p.visible()))
p = tabs_state("b", "backspace")
check("Backspace takes a letter back", p.search[0] == "" and p.rows() == 3)
p = tabs_state("2")
check("a digit is searched for, not a row number", p.search[0] == "2" and not p.done)
p = tabs_state("down", "right")
check("→ moves to the next tab, at its top", p.tab == 1 and p.cursor == 0 and not p.done)
p = tabs_state("left")
check("← from the first tab wraps to the last; there is no Submit tab",
      p.tab == 1 and not p.on_submit)
p = tabs_state("z", "z", "down", "enter")
check("Enter with nothing left does nothing", not p.done and p.cursor == 0, p.cursor)
p = tabs_state("escape")
check("Esc closes", p.done and p.cancelled)
shown = lines(picker.render(tabs_state("e"), 80, 40))
check("the tab line names the tabs, with no checkboxes or Submit",
      "One" in shown[0] and "Two" in shown[0] and "Submit" not in shown[0] and "☐" not in shown[0],
      shown[0])
check("the search line shows what was typed", any(line.startswith("  Search: e") for line in shown))
check("only matching rows are drawn",
      any("beta" in line for line in shown) and not any("alpha" in line for line in shown))
empty = lines(picker.render(tabs_state("q", "q"), 80, 40))
check("an empty result says so", any("Nothing here matches" in line for line in empty))

print("\n--- the run, through a pipe ---")
from prompt_toolkit.input import create_pipe_input  # noqa: E402
from prompt_toolkit.output import DummyOutput  # noqa: E402


def run_with(keys, questions):
    with create_pipe_input() as pipe:
        # A trailing Esc: a picker the keys left waiting cancels - a failure,
        # not a test that hangs. Once it has answered, the Esc is never read.
        pipe.send_text(keys + "\x1b")
        return picker.run(questions, input=pipe, output=DummyOutput())


check("arrow down and Enter answer it", run_with("\x1b[B\r", [question()]) == ["B"])
check("Esc cancels", run_with("\x1b", [question()]) is None)
check("Ctrl+C cancels", run_with("\x03", [question()]) is None)
check("a paste goes into Other whole",
      run_with("4\x1b[200~pasted text\x1b[201~\r", [question()]) == ["pasted text"])
check("a paste on an option row moves to Other and goes in there",
      run_with("\x1b[200~typed\x1b[201~\r", [question()]) == ["typed"])


def checklist_with(keys, labels=("A", "B", "C")):
    with create_pipe_input() as pipe:
        pipe.send_text(keys + "\x1b")
        return picker.checklist("Use these?", labels, input=pipe, output=DummyOutput())


check("checklist gives the checked rows", checklist_with(" \x1b[B\x1b[B \x1b[B\r") == [0, 2])
check("a then Approve checks them all", checklist_with("a4\r") == [0, 1, 2])
check("Esc gives None", checklist_with("\x1b") is None)


def run_split(pieces, questions):
    """Keys sent in pieces with pauses between, as over ssh or a slow link."""
    import threading
    import time
    out = []
    with create_pipe_input() as pipe:
        thread = threading.Thread(target=lambda: out.append(
            picker.run(questions, input=pipe, output=DummyOutput())), daemon=True)
        thread.start()
        for pause, text in pieces:
            time.sleep(pause)
            pipe.send_text(text)
        thread.join(5)
        if thread.is_alive():
            pipe.send_text("\x1b")
            thread.join(5)
    return out[0] if out else "hung"


got = run_split([(0.3, "\x1b"), (0.2, "[B\r")], [question()])
check("an arrow split in two 0.2s apart is still an arrow, not Esc", got == ["B"], got)
check("typing on Other, space included",
      run_with("4my pick\r", [question()]) == ["my pick"])
check("two questions and the Submit tab",
      run_with("2\x1b[B\r\r", two) == ["B", "Key"])

from aetheris import config, remote, screen  # noqa: E402
seen_stdout = []
saved = (config.create_output, remote.unmirrored_stdout, screen.beneath)


def capture(stdout=None, **_kwargs):
    seen_stdout.append(stdout)
    raise OSError("no terminal in this test")


config.create_output = capture
remote.unmirrored_stdout = lambda: "raw terminal"
screen.beneath = lambda stream: ("beneath", stream)
try:
    picker.run([question()])
    check("a picker that cannot open its output raises RuntimeError", False)
except RuntimeError:
    check("a picker that cannot open its output raises RuntimeError", True)
finally:
    config.create_output, remote.unmirrored_stdout, screen.beneath = saved
check("its redraws go to the terminal, past the remote mirror and the screen ledger",
      seen_stdout == [("beneath", "raw terminal")], seen_stdout)

print("\n--- get_user_input ---")
import builtins  # noqa: E402
import contextlib  # noqa: E402
import io  # noqa: E402
from aetheris import tools  # noqa: E402

items = tools._normalise_questions(None, None, [{
    "question": "q", "header": "a very long header", "multiSelect": True,
    "options": ["A", {"label": "B", "description": "b"}, {"description": "x"}]}])
check("options become {label, description}; one without a label is dropped",
      items[0]["options"] == [{"label": "A", "description": ""}, {"label": "B", "description": "b"}],
      items[0]["options"])
check("a header is cut to 12 characters", items[0]["header"] == "a very long ", items[0]["header"])
check("multiSelect is read", items[0]["multi"] is True)
items = tools._normalise_questions("q", ["x", "y"], None)
check("the old what_do/prompt form still works, with a default header",
      [o["label"] for o in items[0]["options"]] == ["x", "y"] and items[0]["header"] == "Q1",
      items)

items = tools._normalise_questions(None, None, "just a sentence?")
check("questions given as one string is a free-text question",
      items == [{"question": "just a sentence?", "header": "Q1", "options": [], "multi": False}],
      items)
saved_out = sys.__stdout__


class _Pipe(io.StringIO):
    def isatty(self):
        return False


class _Tty(io.StringIO):
    def isatty(self):
        return True


sys.__stdout__ = _Pipe()
saved_in, sys.stdin = sys.stdin, _Tty()
try:
    check("no picker when the output is a pipe, even from a terminal", not tools._can_pick())
finally:
    sys.__stdout__, sys.stdin = saved_out, saved_in

asked = {"q": [{"question": "q", "header": "H", "multiSelect": True, "options": ["A", "B"]}]}
real_run, real_can, real_input = picker.run, tools._can_pick, builtins.input


def via_picker(answer):
    picker.run = answer if callable(answer) else (lambda questions: answer)
    tools._can_pick = lambda: True
    try:
        with contextlib.redirect_stdout(io.StringIO()) as out:
            return tools.handle_get_input(questions=asked["q"]), out.getvalue()
    finally:
        picker.run, tools._can_pick = real_run, real_can


result, said = via_picker(["A, B"])
check("the picker's answer is the result", result == "A, B", result)
check("and a summary line stays on the screen", "H" in said and "A, B" in said, said)
from aetheris import tui  # noqa: E402
real_aside, tui._set_aside_type_ahead = tui._set_aside_type_ahead, lambda: True
try:
    result, said = via_picker(["A"])
finally:
    tui._set_aside_type_ahead = real_aside
check("half-typed text set aside is said, as at every other question", "set aside" in said, said)
real_stdout = sys.stdout
quiet_out = io.StringIO()
picker.run, tools._can_pick = (lambda questions: ["A, B"]), (lambda: True)
sys.stdout = config.HeadlessOutput(quiet_out)
try:
    tools.handle_get_input(questions=asked["q"])
finally:
    sys.stdout = real_stdout
    picker.run, tools._can_pick = real_run, real_can
check("under -p the answer line still gets through", "A, B" in quiet_out.getvalue(),
      repr(quiet_out.getvalue()))
result, _ = via_picker(None)
check("cancelling the picker is the cancelled result", "cancelled" in result, result)


def broken(questions):
    raise RuntimeError("no terminal")


builtins.input = lambda prompt="": "1"
try:
    result, _ = via_picker(broken)
finally:
    builtins.input = real_input
check("a picker that cannot start falls back to the numbered questions", result == "A", result)
builtins.input = lambda prompt="": "1, 2"
try:
    with contextlib.redirect_stdout(io.StringIO()):
        result = tools.handle_get_input(questions=asked["q"])
finally:
    builtins.input = real_input
check("numbered multi-choice takes numbers separated by commas", result == "A, B", result)
said_in = iter([",", "2"])
builtins.input = lambda prompt="": next(said_in)
try:
    with contextlib.redirect_stdout(io.StringIO()):
        result = tools.handle_get_input(questions=asked["q"])
finally:
    builtins.input = real_input
check("and a bare comma is asked again, not taken as an empty answer", result == "B", result)

if os.name != "nt":
    print("\n--- through a real terminal, from inside a running event loop ---")
    import pty
    import select
    import time
    child = ("import asyncio, sys; sys.path.insert(0, %r)\n"
             "from aetheris import tools\n"
             "async def turn():\n"
             "    return tools.handle_get_input(questions=[\n"
             "        {'question': 'Which database?', 'header': 'Database',\n"
             "         'options': [{'label': 'Postgres', 'description': 'already run'}, 'SQLite']},\n"
             "        {'question': 'Which login?', 'header': 'Auth', 'options': ['OAuth', 'Key']}])\n"
             "print('GOT', repr(asyncio.run(turn())))\n"
             ) % os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    pid, fd = pty.fork()
    if pid == 0:
        os.environ["AETHERIS_HOME"] = tempfile.mkdtemp(prefix="picker-child-")
        os.execv(sys.executable, [sys.executable, "-c", child])
    output = b""

    def pump(until, seconds=10):
        """Read until `until` shows up, answering the cursor-position queries
        prompt_toolkit sends - a terminal would, and unanswered they stall it."""
        global output
        deadline = time.time() + seconds
        while until not in output and time.time() < deadline:
            ready, _, _ = select.select([fd], [], [], 0.2)
            if not ready:
                continue
            try:
                chunk = os.read(fd, 4096)
            except OSError:
                return
            if b"\x1b[6n" in chunk:
                os.write(fd, b"\x1b[1;1R")
            output += chunk

    pump(b"Submit")
    for keys, shows in ((b"\x1b[B", b"SQLite"), (b"\r", b"Which login?"), (b"1", b"Review"),
                        (b"\r", b"GOT")):
        os.write(fd, keys)
        pump(shows)
    pump(b"\n")
    if b"GOT" not in output:
        os.kill(pid, 9)            # stuck waiting for keys it lost: fail, do not hang
    os.waitpid(pid, 0)
    text = output.decode(errors="replace")
    got = text[text.find("GOT"):]
    check("arrow, Enter, a digit and Submit answer both questions",
          "-> SQLite" in got and "-> OAuth" in got, repr(text[-300:]))
    import re
    plain = re.sub(r"\x1b\[[0-9;?]*[ -/]*[@-~]", "", text)
    check("and the summary lines stay on the screen",
          "? Database › SQLite" in plain and "? Auth › OAuth" in plain, repr(plain[-200:]))

print("\n--- a tall picker gets a screen of its own ---")
many = picker.Picker([{"question": "Q", "header": "Q", "plain": True,
                       "options": [{"label": f"row {i}"} for i in range(40)]}])
check("forty rows on a 40-row terminal: the alternate screen, so the prompt is not left at the top",
      picker._tall(many, 80, 40))
few = picker.Picker([{"question": "Q", "header": "Q", "options": [{"label": "a"}, {"label": "b"}]}])
check("two rows: in line", not picker._tall(few, 80, 40))
tabs = picker.Picker([{"question": "A", "header": "A", "plain": True, "options": []},
                      {"question": "B", "header": "B", "plain": True,
                       "options": [{"label": f"r{i}"} for i in range(40)]}], tabs=True)
check("tabs: the tallest decides, wherever it opens", picker._tall(tabs, 80, 40) and tabs.tab == 0)

print("\n--- a drag over a picker copies, as at the prompt ---")
from prompt_toolkit.data_structures import Point                     # noqa: E402
from prompt_toolkit.mouse_events import MouseButton, MouseEvent, MouseEventType  # noqa: E402
from aetheris import screen                                           # noqa: E402


def mouse(kind, x, y, button=MouseButton.LEFT):
    return MouseEvent(Point(x=x, y=y), kind, button, frozenset())


copied, real_copy = [], screen.copy
screen.copy = lambda text: copied.append(text) or True
wheel = []
sel = picker.Selection(lambda up: wheel.append(up))
drawing = [("", "  ? Pick"), ("", "\n"), ("class:bold", "  1. 한글 row"), ("", "\n"),
           ("", "  2. second"), ("", "\n"), ("", "  keys")]
sel.lit(drawing)
sel.mouse(mouse(MouseEventType.MOUSE_DOWN, 5, 1))
sel.mouse(mouse(MouseEventType.MOUSE_MOVE, 6, 2))
shown = sel.lit(drawing)
check("the rows dragged over are lit", any("reverse" in style for style, _ in shown))
sel.mouse(mouse(MouseEventType.MOUSE_UP, 6, 2, MouseButton.NONE))
check("letting go copies what was crossed, to the column let go on, wide characters as two",
      copied == ["한글 row\n  2. se"], copied)
check("and says so over the key line", "copied" in "".join(t for _, t in sel.lit(drawing)).splitlines()[-1])
copied.clear()
sel.mouse(mouse(MouseEventType.MOUSE_DOWN, 3, 1))
sel.mouse(mouse(MouseEventType.MOUSE_UP, 3, 1, MouseButton.NONE))
check("a click copies nothing", not copied and sel.ends is None)
sel.mouse(mouse(MouseEventType.SCROLL_DOWN, 0, 0, MouseButton.NONE))
check("the wheel moves the list", wheel == [False])
screen.copy = real_copy

print()
if failures:
    print(f"{len(failures)} FAILURE(S): {failures}")
    sys.exit(1)
print("picker checks passed")
