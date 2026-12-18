"""A `/skills`, `/mcp` or `/plugin` taller than the terminal is a list to move through.

Printed, a long one scrolled its top off the screen. At a terminal it opens as
a picker in browse mode - no Other row, no checkboxes - where Enter prints the
one under the cursor in full; anywhere else, and whenever it fits, it is
printed exactly as before. `/plugins` is `/plugin`.
"""
import asyncio
import contextlib
import io
import os
import shutil
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
HOME = tempfile.mkdtemp(prefix="listing-home-")
os.environ["AETHERIS_HOME"] = HOME

from aetheris import config          # noqa: E402
config.SAVE_CHAT_HISTORY = False
config.CLAUDE_COMPAT = False

from aetheris import app, picker, skills, tools, tui   # noqa: E402

failures = []


def check(label, ok, extra=""):
    if not ok:
        failures.append(label)
    print(f"  [{'ok  ' if ok else 'FAIL'}] {label}{f'  {extra}' if extra else ''}")


def plain(labels=("A", "B", "C")):
    return [{"question": "Skills: 3", "header": "Skills", "plain": True,
             "options": [{"label": label, "description": f"about {label}"} for label in labels]}]


def pressed(questions, *keys):
    p = picker.Picker(questions)
    for key in keys:
        p.press(key)
    return p


print("--- browse mode ---")
p = pressed(plain(), "down", "down", "down", "down")
check("the cursor stops on the last item: there is no Other row", p.cursor == 2, p.cursor)
p = pressed(plain(), "down", "enter")
check("Enter picks the row under the cursor", p.done and p.chosen[0] == 1, p.chosen)
p = pressed(plain(), "4")
check("a digit past the end picks nothing", not p.done and p.cursor == 0)
p = pressed(plain(), "x", "y")
check("typing is not an answer", not p.done and p.other[0] == "", p.other)
shown = "".join(text for _, text in picker.render(pressed(plain()), 100, 30))
check("no Other row is drawn", picker.OTHER not in shown and "about C" in shown, shown)
check("and the keys say what Enter does", "Enter shows one in full" in shown)
many = plain([f"s{i}" for i in range(30)])
p = pressed(many, "pagedown", "pagedown")
check("PgDn moves a page at a time", p.cursor == 20, p.cursor)
p = pressed(many, "end", "pageup")
check("End goes to the last, PgUp back a page", p.cursor == 19, p.cursor)
p = pressed(many, "pagedown", "home")
check("Home to the first", p.cursor == 0, p.cursor)
p = pressed(plain(), "escape")
check("Esc closes it", p.done and p.cancelled)

print("\n--- _listing ---")
calls = []


def show():
    for i in range(40):
        print(f"line {i}")


entries = [(f"item {i}", f"about {i}", (lambda i=i: print(f"FULL {i}"))) for i in range(3)]
real_can_pick, real_th, real_browse = tools._can_pick, tui.th, picker.browse


def listing(can_pick, height, answer):
    tools._can_pick = lambda: can_pick
    tui.th = lambda: height
    picker.browse = lambda *a, **k: calls.append(a) or answer
    out = io.StringIO()
    try:
        with contextlib.redirect_stdout(out):
            app._listing(show, "Things", entries)
    finally:
        tools._can_pick, tui.th, picker.browse = real_can_pick, real_th, real_browse
    return out.getvalue()


calls.clear()
out = listing(True, 100, 1)
check("one that fits is printed as before", "line 39" in out and not calls, out[-60:])
out = listing(False, 10, 1)
check("so is one with no terminal to pick on", "line 39" in out and not calls)
out = listing(True, 10, 1)
check("a long one at a terminal is a list", len(calls) == 1 and calls[0][1] == [
    "item 0", "item 1", "item 2"], str(calls))
check("and Enter prints that one in full, not the whole listing",
      "FULL 1" in out and "line 39" not in out, out)
out = listing(True, 10, None)
check("Esc leaves one line behind", "Things: 3 - closed" in out and "line" not in out, out)
picker_error = lambda *a, **k: (_ for _ in ()).throw(RuntimeError("no terminal"))
tools._can_pick, tui.th, picker.browse = (lambda: True), (lambda: 10), picker_error
out = io.StringIO()
try:
    with contextlib.redirect_stdout(out):
        app._listing(show, "Things", entries)
finally:
    tools._can_pick, tui.th, picker.browse = real_can_pick, real_th, real_browse
check("a picker that cannot start falls back to printing", "line 39" in out.getvalue())

print("\n--- /skills goes through it ---")
for i in range(30):
    path = os.path.join(HOME, "skills", f"s{i:02d}", "SKILL.md")
    os.makedirs(os.path.dirname(path))
    with open(path, "w", encoding="utf-8") as handle:
        handle.write(f"---\nname: s{i:02d}\ndescription: Skill number {i}\n---\nBody.\n")
origin = os.getcwd()
os.chdir(HOME)          # not the checkout, whose ./skills would be listed too
skills.discover_skills(force=True)


class Chat:
    pass


chat = Chat()
chat.messages, chat.session_id, chat.mcp_servers = [{"role": "system", "content": "s"}], None, []


def run(line):
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        asyncio.run(app._slash_command(chat, line, line.lower()))
    return out.getvalue()


calls.clear()
tools._can_pick, tui.th = (lambda: True), (lambda: 20)
picker.browse = lambda *a, **k: calls.append(a) or 3
try:
    out = run("/skills")
finally:
    tools._can_pick, tui.th, picker.browse = real_can_pick, real_th, real_browse
check("thirty skills on a short terminal open as a list", len(calls) == 1
      and len(calls[0][1]) == 30, str(len(calls)))
check("and the picked one is shown in full", "s03" in out and "Skill number 3" in out
      and "s04" not in out, out)

print("\n--- /plugins ---")
out = run("/plugins")
check("/plugins lists the plugins, as /plugin does", "Plugins" in out and "None." in out, out)
check("and it is in the / menu", any(row[0] == "/plugins" for row in tui.complete_command("/plug")))

print("\n--- /mcp tools <name> ---")
from aetheris import mcp_client   # noqa: E402


class Server:
    def __init__(self, name, count):
        self.name, self.state, self.source, self.prompts, self.resources = name, "connected", "user", [], []
        self.info, self.transport, self.spec, self.target, self.error = {}, None, {"url": "u"}, "u", ""
        self.config_file, self.slug, self.signed_out = "", name, False
        self.tools = [{"name": f"{name}_tool{i}", "description": f"does {i}",
                       "inputSchema": {"type": "object", "required": ["query"],
                                       "properties": {"query": {"type": "string",
                                                                "description": "what to find"},
                                                      "limit": {"type": "integer"}}}}
                      for i in range(count)]


servers = {"gmail": Server("gmail", 30), "drive": Server("drive", 30)}
real_all, real_get = mcp_client.all_servers, mcp_client.get_server
mcp_client.all_servers = lambda: list(servers.values())
mcp_client.get_server = lambda name: servers.get(name)
calls.clear()
tools._can_pick, tui.th = (lambda: True), (lambda: 20)
picker.browse = lambda *a, **k: calls.append(a) or 2
try:
    out = run("/mcp tools gmail")
finally:
    tools._can_pick, tui.th, picker.browse = real_can_pick, real_th, real_browse
    mcp_client.all_servers, mcp_client.get_server = real_all, real_get
check("thirty tools of one server open as a list of that server's tools only",
      len(calls) == 1 and len(calls[0][1]) == 30
      and all("gmail_tool" in label for label in calls[0][1]), str(calls[:1])[:300])
check("and the picked one is shown in full, with what it takes",
      "gmail_tool2" in out and "query" in out and "what to find" in out
      and "gmail_tool3" not in out, out)

os.chdir(origin)
shutil.rmtree(HOME, ignore_errors=True)
print()
if failures:
    print(f"{len(failures)} FAILURE(S): {failures}")
    sys.exit(1)
print("listing checks passed")
