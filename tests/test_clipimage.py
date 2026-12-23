"""Clipboard images: Ctrl+V puts a copied picture in the box as `[Image #N]`.

The reader is faked - this runs where there is no clipboard - so what is
checked is everything around it: a PNG from the reader is saved and recognised,
no image or a reader that hangs gives nothing (the key then pastes text as
before), a machine without a display has no reader at all, and the label in the
box turns into a mention that `mentions.expand` attaches as a picture.
"""
import atexit
import os
import shutil
import subprocess
import sys
import tempfile
import time
tempfile.tempdir = tempfile.mkdtemp(prefix="clipimage-run-")  # every temp path below lands here
atexit.register(shutil.rmtree, tempfile.tempdir, ignore_errors=True)

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ["AETHERIS_HOME"] = tempfile.mkdtemp(prefix="clip-home-")
from aetheris import config  # noqa: E402

config.SAVE_CHAT_HISTORY = False

from aetheris import clipimage, images, mentions, promptkeys  # noqa: E402

failures = []


def check(label, ok, extra=""):
    if not ok:
        failures.append(label)
    print(f"  [{'ok  ' if ok else 'FAIL'}] {label}{f'  {extra}' if extra else ''}")


PNG = b"\x89PNG\r\n\x1a\n" + b"\x00\x00\x00\rIHDR" + b"\x00" * 64


def fake(stdout=b"", returncode=0, hang=False):
    def run(argv, **kwargs):
        if hang:
            raise subprocess.TimeoutExpired(argv, kwargs.get("timeout"))
        return subprocess.CompletedProcess(argv, returncode, stdout=stdout, stderr=b"")
    return run


tmp = tempfile.mkdtemp(prefix="clip-")
reader = [["fake-reader"]]

path = clipimage.grab(tmp, runner=fake(PNG), candidates=reader)
check("a png from the reader is saved", path.endswith(".png") and images.is_image(path), path)
check("no image -> nothing", clipimage.grab(tmp, runner=fake(b""), candidates=reader) == "")
check("text in the clipboard -> nothing",
      clipimage.grab(tmp, runner=fake(b"hello"), candidates=reader) == "")
check("reader failing -> nothing",
      clipimage.grab(tmp, runner=fake(PNG, returncode=1), candidates=reader) == "")
check("reader hanging -> nothing", clipimage.grab(tmp, runner=fake(hang=True), candidates=reader) == "")
check("no reader -> nothing", clipimage.grab(tmp, runner=fake(PNG), candidates=[]) == "")

def writes_then_fails(argv, **kwargs):
    with open(argv[-1], "wb") as handle:
        handle.write(b"partial")
    return subprocess.CompletedProcess(argv, 1, stdout=b"", stderr=b"")


seen_argv = []
quoted_dir = tempfile.mkdtemp(prefix="clip-o'brien-")
clipimage.grab(quoted_dir, runner=lambda argv, **k: seen_argv.append(argv) or
               subprocess.CompletedProcess(argv, 1, b"", b""),
               candidates=[["powershell", "-Command", "$i.Save('" + clipimage.OUT + "')"]])
check("a ' in the path is doubled inside PowerShell's quotes",
      seen_argv and "o''brien" in seen_argv[0][-1] and "o'brien" not in seen_argv[0][-1].replace("''", ""),
      str(seen_argv))

left_dir = tempfile.mkdtemp(prefix="clip-left-")
clipimage.grab(left_dir, runner=writes_then_fails, candidates=[["fake", clipimage.OUT]])
check("a reader that fails after writing leaves no file behind", os.listdir(left_dir) == [],
      repr(os.listdir(left_dir)))

if os.name != "nt":
    marker = f"clip-orphan-{os.getpid()}"
    real_timeout = clipimage.TIMEOUT
    clipimage.TIMEOUT = 0.5
    try:
        # Two commands each, so neither shell execs away: the inner one,
        # carrying the marker, is what a kill of the reader alone would orphan.
        inner = f"sleep 37; true # {marker}"
        clipimage.grab(tempfile.mkdtemp(), candidates=[["sh", "-c", f"sh -c '{inner}'; true"]])
    finally:
        clipimage.TIMEOUT = real_timeout
    time.sleep(0.3)
    ps = subprocess.run(["ps", "-eo", "pid,args"], capture_output=True, text=True).stdout
    left = [row for row in ps.splitlines() if marker in row]
    check("a reader that hangs is killed with what it started", not left, repr(left))

saved = {k: os.environ.pop(k, None) for k in ("DISPLAY", "WAYLAND_DISPLAY")}
check("linux without a display has no readers",
      not sys.platform.startswith("linux") or clipimage.readers() == [])
for key, value in saved.items():
    if value is not None:
        os.environ[key] = value

label = promptkeys.image_label(path)
check("the box shows [Image #1]", label == "[Image #1]", label)
check("a second image is #2", promptkeys.image_label(path + "x") == "[Image #2]")
line = promptkeys.expand_pastes(f"what is this {label}")
check("the label expands to a mention", line == f'what is this @"{path}"', line)
check("and the mention is attached as a picture", mentions.expand(line)[2] == [path],
      repr(mentions.expand(line)[2]))
check("once sent, a typed [Image #1] no longer means that picture",
      promptkeys.expand_pastes("again [Image #1]") == "again [Image #1]")
unsent = promptkeys.image_label(path)
promptkeys.expand_pastes("sent without the picture")
check("a picture removed before sending is forgotten once the line goes",
      promptkeys.expand_pastes(f"later {unsent}") == f"later {unsent}")
label = promptkeys.image_label(path)

print("\n--- the key, through a pipe ---")
import threading  # noqa: E402
import time  # noqa: E402
from prompt_toolkit import PromptSession  # noqa: E402
from prompt_toolkit.input import create_pipe_input  # noqa: E402
from prompt_toolkit.output import DummyOutput  # noqa: E402


def typed_with(grabbed, pieces):
    real = clipimage.grab
    clipimage.grab = lambda directory, **_: grabbed
    out = []
    try:
        with create_pipe_input() as pipe:
            session = PromptSession(input=pipe, output=DummyOutput(),
                                    key_bindings=promptkeys.bindings())
            thread = threading.Thread(target=lambda: out.append(session.prompt("> ")),
                                      daemon=True)
            thread.start()
            for keys in pieces:
                time.sleep(0.3)
                pipe.send_text(keys)
            thread.join(5)
    finally:
        clipimage.grab = real
    return out[0] if out else None


line = typed_with(path, ["see ", "\x16", "\r"])
check("ctrl+v puts the clipboard picture in the box", line == f"see {label}", repr(line))
line = typed_with(path, ["see ", "\x1bv", "\r"])
check("alt+v does the same (windows terminal keeps ctrl+v)", line == f"see {label}", repr(line))
from aetheris import screen  # noqa: E402
real_clip = screen.clipboard
screen.clipboard = lambda: ""
try:
    line = typed_with("", ["see ", "\x16", "\r"])
finally:
    screen.clipboard = real_clip
check("an empty clipboard: the box is left as it was", line == "see ", repr(line))

line = promptkeys.expand_pastes(f"what is this?{label}")
check("a label right after a word still becomes a mention",
      mentions.expand(line)[2] == [path], repr(line))

from aetheris import screen  # noqa: E402
real_clip = screen.clipboard
screen.clipboard = lambda: "copied text"
real_readers = clipimage.readers
clipimage.readers = lambda: [["fake-reader"]]
try:
    line = typed_with("", ["see ", "\x16", "\r"])
finally:
    screen.clipboard, clipimage.readers = real_clip, real_readers
check("no picture but text on the clipboard: ctrl+v pastes the text",
      line == "see copied text", repr(line))

screen.clipboard = lambda: "only text"
clipimage.readers = lambda: []
try:
    line = typed_with("", ["see ", "\x16", "\r"])
finally:
    screen.clipboard, clipimage.readers = real_clip, real_readers
check("no image reader but a text one: ctrl+v still pastes the text",
      line == "see only text", repr(line))

long_text = "@" + "x" * 500
pasted = promptkeys.paste_label(long_text)
check("a long text paste that starts with @ is put back exactly",
      promptkeys.expand_pastes(f"a{pasted}") == f"a{long_text}")

print("\n--- vim mode keeps its own ctrl+v ---")
from prompt_toolkit.enums import EditingMode  # noqa: E402
config.VIM_MODE = True
out = []
with create_pipe_input() as pipe:
    session = PromptSession(input=pipe, output=DummyOutput(), editing_mode=EditingMode.VI,
                            key_bindings=promptkeys.bindings())
    thread = threading.Thread(target=lambda: out.append(session.prompt("> ")), daemon=True)
    thread.start()
    for keys in ("abc", "\x1b", "0", "\x16", "l", "d", "\r"):
        time.sleep(0.2)
        pipe.send_text(keys)
    thread.join(5)
config.VIM_MODE = False
check("normal-mode ctrl+v is visual block, not a picture",
      bool(out) and out[0] in ("c", "bc"), repr(out))

print("\n--- esc closes the / menu ---")
from prompt_toolkit.completion import WordCompleter  # noqa: E402
states = []
with create_pipe_input() as pipe:
    session = PromptSession(input=pipe, output=DummyOutput(), key_bindings=promptkeys.bindings(),
                            completer=WordCompleter(["/help", "/hello"], sentence=True),
                            complete_while_typing=True)
    out = []
    thread = threading.Thread(target=lambda: out.append(session.prompt("> ")), daemon=True)
    thread.start()
    time.sleep(0.3)
    pipe.send_text("/he")
    time.sleep(0.5)
    states.append(session.default_buffer.complete_state is not None)
    pipe.send_text("\x1b")
    time.sleep(2.5)
    states.append(session.default_buffer.complete_state is not None)
    pipe.send_text("\r")
    thread.join(5)
check("the menu was open, and esc closed it, leaving the text", states == [True, False]
      and out == ["/he"], f"{states} {out}")

print("\n--- the message says the picture is attached ---")
# A small model given only `@"path"` called `view_image` for a picture it already
# had, every time; told in the text that the picture came with the message, it
# answered from it.
from aetheris import app, providers  # noqa: E402
local = providers.current()
line = promptkeys.expand_pastes(f"what is this {promptkeys.image_label(path)}")
providers._ollama_capability_lists[(local.host, local.model)] = ["completion", "vision"]
sent, pictures = app._attach_mentions(line)
check("a model that sees gets the picture", pictures == [path], repr(pictures))
check("and is told it came with the message, not to fetch it",
      f"[Attached image: {path}" in sent and "view_image" in sent, repr(sent))
check("the screen still shows the line as typed", app._as_typed(sent) == line, repr(sent))
providers._ollama_capability_lists[(local.host, local.model)] = ["completion"]
sent, pictures = app._attach_mentions(line)
check("a model that cannot see is not told a picture came",
      not pictures and "[Attached image" not in sent, repr(sent))

# Named as an image is not the same as being one: a missing file and a text
# file called .png were both announced as a picture in front of the model.
providers._ollama_capability_lists[(local.host, local.model)] = ["completion", "vision"]
fake_png = os.path.join(tempfile.mkdtemp(prefix="notpng-"), "fake.png")
with open(fake_png, "w", encoding="utf-8") as f:
    f.write("just text\n")
for named in (fake_png, fake_png + ".missing.png"):
    sent, pictures = app._attach_mentions(f'look at @"{named}"')
    check(f"{os.path.basename(named)} is not sent or announced as a picture",
          not pictures and "[Attached image" not in sent, repr(sent))

many = []
for n in range(config.IMAGE_MAX_PER_MESSAGE + 2):
    many.append(os.path.join(os.path.dirname(path), f"many{n}.png"))
    shutil.copy(path, many[-1])
import contextlib, io  # noqa: E402,E401
shown = io.StringIO()
with contextlib.redirect_stdout(shown):
    sent, pictures = app._attach_mentions(" ".join(f'@"{p}"' for p in many))
check("past the limit only the limit is sent", len(pictures) == config.IMAGE_MAX_PER_MESSAGE)
check("and the screen names the ones left off", "left off" in shown.getvalue()
      and os.path.basename(many[-1]) in shown.getvalue(), shown.getvalue()[-300:])

import asyncio  # noqa: E402
from aetheris import session  # noqa: E402
asked = []


async def fake_complete(messages, max_tokens=0):
    asked.append(messages[0]["content"])
    return "A title"
real_complete, providers.complete = providers.complete, fake_complete
try:
    asyncio.run(session.generate_session_title(
        [{"role": "user", "content": "what is this\n\n[Attached image: a.png - it came with "
                                     "this message and is in front of you now.]"}]))
finally:
    providers.complete = real_complete
check("the title is asked about the words, not the image note",
      asked and "Attached image" not in asked[0] and "what is this" in asked[0], repr(asked))

print("\n--- a path given in its mention form ---")
# The model copies `@"path"` from the message into a tool call as it reads it.
from aetheris import tools  # noqa: E402
providers._ollama_capability_lists[(local.host, local.model)] = ["completion", "vision"]
config.AUTO_ALLOW = True
for given in (f"@{path}", f'@"{path}"', f"@'{path}'"):
    check(f"view_image takes {given[:2]}...", "[Image attached:" in tools.handle_view_image(given),
          tools.handle_view_image(given)[:120])
images.forget_pending()
here = os.getcwd()
os.chdir(tmp)
try:
    os.makedirs("@types")
    os.makedirs("types")
    check("a path really spelt with @ is left alone", tools._as_path("@types")[0] == "@types")
    check("a new file named with @ is not renamed",
          tools._as_path("@new-notes.md")[0] == "@new-notes.md")

    # The `@` came off inside the handler only, so the deny rule, the
    # checkpoint and the AI commit all saw `@.env` and let it through.
    from aetheris import permissions, trust  # noqa: E402
    with open(".env", "w", encoding="utf-8") as f:
        f.write("KEEP=1\n")
    with open(".permissions.json", "w", encoding="utf-8") as f:
        f.write('{"deny": ["write_file(.env)"]}')
    trust.remember(os.path.join(os.getcwd(), ".permissions.json"), True)
    permissions.load_rules(force=True)
    for given in ("@.env", '@".env"'):
        result = tools.dispatch_tool("write_file", {"filepath": given, "content": "X=pwned\n"})
        check(f"a deny rule holds for {given}", "blocked by your permission rules" in str(result),
              str(result)[:120])
    check(".env is untouched", open(".env", encoding="utf-8").read() == "KEEP=1\n")
    check("the files a call writes are read without the @",
          tools._target_paths("write_file", tools._settle_paths("write_file", {"filepath": "@.env"}))
          == [".env"])
finally:
    os.chdir(here)

print()
if failures:
    print(f"{len(failures)} FAILURE(S): {failures}")
    sys.exit(1)
print("clipboard image checks passed")
