"""The question picker behind `get_user_input`, the way Claude Code asks.

- **The state.** `picker.Picker` takes key names and nothing else: arrows and
  digits choose, the last row is Other and is typed into in place, a
  multi-choice question toggles, several questions are tabs ending in a
  Submit tab that will not submit an unanswered question.

Run:  python tests/test_picker.py
"""
import os
import sys
import tempfile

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

print()
if failures:
    print(f"{len(failures)} FAILURE(S): {failures}")
    sys.exit(1)
print("picker checks passed")
