"""What `/help` or a listing printed comes back after a resize and a resume.

A redraw draws the conversation from its messages, and a listing is in none
of them, so a wider window used to wipe it. It is kept now beside the
transcript (`transcript.aside`), saved with the session, and drawn again
between the messages it came after. Only commands that report: never one
that can print a key or a token.
"""
import contextlib
import io
import json
import os
import shutil
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
HOME = tempfile.mkdtemp(prefix="asides-home-")
os.environ["AETHERIS_HOME"] = HOME

from aetheris import config          # noqa: E402
config.SAVE_CHAT_HISTORY = True

from aetheris import app, session, transcript   # noqa: E402

failures = []


def check(label, ok, extra=""):
    if not ok:
        failures.append(label)
    print(f"  [{'ok  ' if ok else 'FAIL'}] {label}{f'  {extra}' if extra else ''}")


def replayed(messages):
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        app._replay_session(messages)
    return out.getvalue()


print("--- which commands are kept ---")
for cmd, kept in (("/help", True), ("/skills", True), ("/mcp", True), ("/mcp tools", True),
                  ("/mcp login github", False), ("/remote", False), ("/connect", False),
                  ("/clear", False)):
    out = io.StringIO()
    real = sys.stdout
    sys.stdout = out
    try:
        with app._kept_output(cmd) as printed:
            print("listing")
    finally:
        sys.stdout = real
    check(f"{cmd} {'is' if kept else 'is not'} kept", bool(printed) == kept
          and out.getvalue() == "listing\n", str(printed))

print("\n--- put back between the messages ---")
transcript.reset()
messages = [{"role": "system", "content": "s"},
            {"role": "user", "content": "first question"},
            {"role": "assistant", "content": "first answer"},
            {"role": "user", "content": "second question"},
            {"role": "assistant", "content": "second answer"}]
transcript.aside(3, "/help", "  HELP TEXT\n")
transcript.aside(5, "/skills", "  SKILLS TEXT\n")
transcript.aside(99, "/mcp", "  MCP TEXT\n")      # past the end, as after a compaction
out = replayed(messages)
order = [out.find(s) for s in ("first answer", "/help", "HELP TEXT", "second question",
                               "second answer", "SKILLS TEXT", "MCP TEXT")]
check("each where it was typed, after the messages before it", -1 not in order
      and order == sorted(order), str(order))

print("\n--- saved with the session, and loaded back ---")
session_id = session.save_session(messages, "")
with open(os.path.join(config.SESSION_DIR, f"{session_id}.json"), encoding="utf-8") as f:
    saved = json.load(f)
check("the file keeps them", [a["line"] for a in saved["transcript"]["asides"]]
      == ["/help", "/skills", "/mcp"], str(saved.get("transcript", {}).keys()))
transcript.reset()
check("a new conversation has none", transcript.asides() == [])
from aetheris import sidebar  # noqa: E402
sidebar.CHANGED.append("left-behind.txt")
loaded = app._adopt_session(session.load_session(session_id))
check("the panel's changed files belong to the conversation left behind",
      not sidebar.CHANGED, str(sidebar.CHANGED))
out = replayed(loaded)
check("a resumed one draws them again", "HELP TEXT" in out and "SKILLS TEXT" in out
      and out.find("HELP TEXT") < out.find("second question"))

print("\n--- a resume drawn from the record of turns ---")
transcript.reset()
transcript.start("first question")
transcript.said("first answer")
transcript.aside(3, "/help", "  HELP TEXT\n")
transcript.start("second question")
transcript.said("second answer")
session_id = session.save_session(messages, "")
transcript.reset()
loaded = app._adopt_session(session.load_session(session_id))
out = io.StringIO()
with contextlib.redirect_stdout(out):
    app._draw_loaded(loaded)
out = out.getvalue()
check("it goes between the turns it came between",
      0 <= out.find("first answer") < out.find("HELP TEXT") < out.find("second question"),
      str([out.find(s) for s in ("first answer", "HELP TEXT", "second question")]))

print("\n--- review findings ---")


class Wrapper:
    """What the remote's mirror or the screen recorder put on sys.stdout."""

    def __init__(self, target):
        self.target = target

    def write(self, text):
        return self.target.write(text)


real = sys.stdout
sink = io.StringIO()
sys.stdout = sink
try:
    with app._kept_output("/mcp") as printed:
        sys.stdout = Wrapper(sys.stdout)            # wrapped under it mid-command
        print("during")
    outer = sys.stdout
    print("after")
finally:
    sys.stdout = real
chain, layer = [], outer
while layer is not None:
    chain.append(type(layer).__name__)
    layer = getattr(layer, "__dict__", {}).get("target")
check("a command that wraps stdout does not leave the tee in the chain",
      "_Tee" not in chain and "after" in sink.getvalue(), str(chain))
check("and what it printed is not kept", printed == [], str(printed))
check("/set is not kept: it can restart the remote", not app._kept_output("/set").__enter__())
masked = app._masked("  stdio: npx -y ctx --api-key ctx7sk-abc123\x1b[0m\n"
                     "  http: https://h/mcp?token=s3cr3t&x=1 and https://u:pw@h/\n")
check("a key on a command line, in a URL or as a password is masked before it is kept",
      "ctx7sk-abc123" not in masked and "s3cr3t" not in masked and "pw@" not in masked
      and "--api-key ****\x1b[0m" in masked and "x=1" in masked, repr(masked))
plain = app._masked("  re-authenticate the server\n  --api-key\n  next line\n")
check("a word with a dash in it, or a flag at a line's end, masks nothing",
      plain == "  re-authenticate the server\n  --api-key\n  next line\n", repr(plain))
leaky = app._masked('curl -H "X-Api-Key: K1" --token "two words K2" https://u:K3@h/ ; '
                    "MY_API_KEY=K4 ./x --password K5 -H 'Authorization: Bearer K6' "
                    "export GITHUB_TOKEN=K7 accessToken=K8 mysql -pK9\n")
check("headers, env assignments, quoted values and mysql -p are masked too",
      not any(f"K{n}" in leaky for n in range(1, 10)), repr(leaky))
harmless = "--max-tokens 5 --tokenizer gpt2 --keyboard us --author bob --secret-name foo -p 8080\n"
check("a flag that only contains a secret word is left alone",
      app._masked(harmless) == harmless, repr(app._masked(harmless)))
lost = app._Tee(io.StringIO(), None)
lost.write("after it was taken off")
check("a tee taken off keeps nothing more", lost._kept is None
      and lost.target.getvalue() == "after it was taken off")
transcript.reset()
transcript.aside(40, "/help", "HELP\n")
session.save_session(messages[:3], "")
check("a shortened conversation keeps its asides at its end, not at 40",
      transcript.asides()[0]["at"] == 3, str(transcript.asides()))

print("\n--- held to a size ---")
transcript.reset()
transcript.aside(1, "/diff", "x" * (transcript.ASIDE_CHARS + 500))
check("a huge one is cut", len(transcript.asides()[0]["text"]) < transcript.ASIDE_CHARS + 10)
for i in range(transcript.ASIDES_KEPT + 5):
    transcript.aside(1, f"/help {i}", "text\n")
check("and only the newest are kept", len(transcript.asides()) == transcript.ASIDES_KEPT
      and transcript.asides()[-1]["line"] == f"/help {transcript.ASIDES_KEPT + 4}")
with transcript.paused():
    transcript.aside(1, "/help", "redrawn\n")
check("a redraw does not record what it draws again",
      all(a["text"] != "redrawn\n" for a in transcript.asides()))

shutil.rmtree(HOME, ignore_errors=True)
print()
if failures:
    print(f"{len(failures)} FAILURE(S): {failures}")
    sys.exit(1)
print("aside checks passed")
