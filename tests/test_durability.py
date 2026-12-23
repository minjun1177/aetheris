"""Two things that only show up when something goes wrong.

* Files that must survive a crash mid-write. `open(path, "w")` truncates before
  it writes, so being killed in between leaves an empty file where a session
  transcript or an API key used to be.
* The context estimate. Under-counting is what silently overflows a context
  window, and the flat 3.5 characters-per-token this used to assume under-counts
  Korean badly.
"""
import atexit
import json
import os
import shutil
import subprocess
import sys
import tempfile
tempfile.tempdir = tempfile.mkdtemp(prefix="durability-run-")  # every temp path below lands here
atexit.register(shutil.rmtree, tempfile.tempdir, ignore_errors=True)

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from aetheris import atomic
from aetheris import context

failures = []


def check(label, ok, extra=""):
    if not ok:
        failures.append(label)
    print(f"  [{'ok  ' if ok else 'FAIL'}] {label}{f'  {extra}' if extra else ''}")


work = tempfile.mkdtemp(prefix="durability-")

print("--- atomic writes ---")
target = os.path.join(work, "session.json")
atomic.write_json(target, {"messages": ["안녕"], "n": 1})
check("it writes", json.load(open(target, encoding="utf-8"))["messages"] == ["안녕"])
check("non-ASCII survives", "안녕" in open(target, encoding="utf-8").read())

atomic.write_json(target, {"messages": ["두 번째"], "n": 2})
check("it replaces", json.load(open(target, encoding="utf-8"))["n"] == 2)
check("no temporary files left behind",
      [f for f in os.listdir(work) if f.startswith(".tmp-")] == [],
      str(os.listdir(work)))

# The value is serialised before anything is opened, so a value that cannot be
# encoded must leave the good file exactly as it was.
class Unserialisable:
    pass

try:
    atomic.write_json(target, {"bad": Unserialisable()})
    check("a bad value is refused", False, "it wrote anyway")
except TypeError:
    check("a bad value is refused", True)
check("and the old file is untouched",
      json.load(open(target, encoding="utf-8"))["n"] == 2)
check("still no temporaries", [f for f in os.listdir(work) if f.startswith(".tmp-")] == [])

secret = os.path.join(work, "providers.json")
atomic.write_json(secret, {"api_key": "sk-test"}, private=True)
check("a private file is still written and readable",
      json.load(open(secret, encoding="utf-8"))["api_key"] == "sk-test")
if os.name == "nt":
    # Windows has no POSIX mode bits - `chmod` there toggles the read-only
    # flag and nothing else, and a file's access is decided by the ACL it
    # inherits from its directory. There is no "600" to assert, so this says
    # so rather than asserting something that cannot be true.
    print("  [skip] owner-only permissions are POSIX; Windows uses ACLs")
else:
    check("a private file is owner-only", oct(os.stat(secret).st_mode)[-3:] == "600",
          oct(os.stat(secret).st_mode)[-3:])
    # In a process of its own: the umask is the whole process's.
    made = f"""import os, sys
sys.path.insert(0, {os.path.dirname(os.path.dirname(os.path.abspath(__file__)))!r})
from aetheris import atomic
name = sys.argv[1]
atomic.write_text(name, "new")
new = os.stat(name).st_mode & 0o777
os.chmod(name, 0o640)
atomic.write_text(name, "changed")
print(oct(new), oct(os.stat(name).st_mode & 0o777), oct(os.umask(0)))
"""
    for mask, mode in ((0o022, 0o644), (0o002, 0o664), (0o077, 0o600)):
        said = subprocess.run([sys.executable, "-c", made, os.path.join(work, f"new-{mask}")],
                              umask=mask, capture_output=True, text=True)
        check(f"an ordinary new file follows the umask ({mask:03o}), an old one keeps its mode",
              said.stdout.split() == [oct(mode), "0o640", oct(mask)], said.stdout + said.stderr[-300:])

# The real claim is that a reader never sees a half-written file. Kill the writer
# mid-write and check what a reader would have found.
victim = os.path.join(work, "victim.json")
atomic.write_json(victim, {"kept": "original"})
script = f'''
import os, sys, time
sys.path.insert(0, {os.path.dirname(os.path.dirname(os.path.abspath(__file__)))!r})
from aetheris import atomic
real = atomic.write_text
def slow(path, data, private=False):
    # Stall between writing the temporary file and swapping it in.
    import tempfile
    d = os.path.dirname(os.path.abspath(path))
    fd, tmp = tempfile.mkstemp(dir=d, prefix=".tmp-")
    os.write(fd, b"{{corrupt")
    os.close(fd)
    time.sleep(30)
    os.replace(tmp, path)
slow({victim!r}, "x")
'''
proc = subprocess.Popen([sys.executable, "-c", script])
import time as _time
_time.sleep(1.5)
mid_write = open(victim, encoding="utf-8").read()
proc.kill()
proc.wait()
check("a killed writer leaves the old file whole",
      json.loads(mid_write).get("kept") == "original", repr(mid_write[:40]))

if hasattr(os, "symlink"):
    real_file = os.path.join(work, "real.txt")
    link = os.path.join(work, "link.txt")
    atomic.write_text(real_file, "before\n")
    try:
        os.symlink(real_file, link)
    except OSError:              # Windows without the privilege to make one
        link = ""
    if link:
        atomic.write_text(link, "after\n")
        check("writing through a symlink keeps the link",
              os.path.islink(link), str(os.path.islink(link)))
        check("and changes the file it points at",
              open(real_file, encoding="utf-8").read() == "after\n")

print("\n--- the context estimate ---")
korean = [{"role": "user", "content": "안녕하세요. 이 하네스는 로컬 모델을 위한 도구 실행 환경입니다." * 8}]
english = [{"role": "user", "content": "This harness is a tool execution environment." * 12}]

flat = int(sum(len(m["content"]) for m in korean) / 3.5)
new = context._estimate_tokens(korean)
check("Korean is no longer counted as if it were English", new > flat * 1.3,
      f"flat 3.5 said {flat}, now {new}")
check("English is still counted sensibly",
      0 < context._estimate_tokens(english) < len(english[0]["content"]),
      str(context._estimate_tokens(english)))

wide = context._wide_chars("안녕 hello 漢字 かな")   # 2 Hangul + 2 Han + 2 Kana
check("wide scripts are counted apart from Latin", wide == 6, str(wide))
# Each range's ends are wide, and the characters just outside them are not.
edges = "\u1100\u11ff\u2e80\ua4cf\uac00\ud7a3\uf900\ufaff\uff00\uff60"
outside = "\u10ff\u1200\u2e7f\ua4d0\uabff\ud7a4\uf8ff\ufb00\ufeff\uff61"
check("every range is counted inclusively",
      context._wide_chars(edges) == len(edges) and context._wide_chars(outside) == 0,
      f"{context._wide_chars(edges)}/{len(edges)}, {context._wide_chars(outside)}")

# The sidebar counts the whole conversation on every keystroke: a long one
# used to cost ~50ms a key on a Raspberry Pi, typing included.
import time as _time
long_chat = [{"role": "user", "content": f"turn {i} " + "한국어 and code() " * 2000}
             for i in range(10)]
context._estimate_tokens(long_chat)
start = _time.perf_counter()
for _ in range(10):
    context._estimate_tokens(long_chat)
per_call = (_time.perf_counter() - start) / 10
check("recounting an unchanged long conversation is quick", per_call < 0.002,
      f"{per_call * 1000:.1f}ms a count")

before = context._estimate_tokens(korean)
context.observe_usage(korean, int(before * 1.5))
after = context._estimate_tokens(korean)
check("a provider's real count moves the estimate", after > before,
      f"{before} -> {after}")
for _ in range(30):
    context.observe_usage(korean, int(context._raw_estimate(korean) * 1.5))
check("and it converges on it",
      abs(context._estimate_tokens(korean) - context._raw_estimate(korean) * 1.5) < 3,
      str(context._estimate_tokens(korean)))

settled = context._correction
context.observe_usage(korean, 999999)
check("a nonsense count is ignored", context._correction == settled)
context.observe_usage([{"role": "user", "content": "hi"}], 5000)
check("too short a sample is ignored", context._correction == settled)
context.observe_usage(korean, 0)
check("a provider that reports nothing is ignored", context._correction == settled)

# ---------------------------------------------------------------------------
print("\n--- a trimmed tool result keeps the line that mattered ---")
# The answer in a traceback is its last line. Keeping only the front kept
# "Traceback (most recent call last):" and deleted "RuntimeError: kaboom", and
# `manage_context` writes the trimmed list back, so it was gone for good.
FAILED = ("[Tool Result for 'run_cmd']:\n"
          "[Error] run_cmd(command='python3 boom.py'): Command failed (exit code 1).\n"
          "Traceback (most recent call last):\n"
          + '  File "lib.py", line 1, in inner\n' * 200
          + "RuntimeError: kaboom")

trimmed = context._trim_tool_results(
    [{"role": "user", "content": FAILED}], max_chars=400)[0]["content"]

check("it is actually shorter", len(trimmed) < len(FAILED) and len(trimmed) < 600,
      f"{len(FAILED)} -> {len(trimmed)}")
check("the exception survives", "RuntimeError: kaboom" in trimmed)
check("so does the call that failed", "python3 boom.py" in trimmed)
check("and it says what it dropped", "omitted from the middle" in trimmed)

short = "[Tool Result for 'read_file']:\nline one\nline two"
check("a result under the ceiling is untouched",
      context._trim_tool_results([{"role": "user", "content": short}],
                                 max_chars=400)[0]["content"] == short)
check("a message that is not a tool result is untouched",
      context._trim_tool_results([{"role": "user", "content": "x" * 900}],
                                 max_chars=400)[0]["content"] == "x" * 900)

# ---------------------------------------------------------------------------
print("\n--- trimming happens because of the budget, not on principle ---")
# It used to run at a flat 3000 characters every turn, whatever the budget. With
# a 65536 context and 49,000 tokens spare, reading a 12,000-character file
# returned a quarter of it and threw the rest away for good.
import asyncio                                                     # noqa: E402
from aetheris import config as cfg                           # noqa: E402

BIG = "[Tool Result for 'read_file']:\n" + "x = 1\n" * 1600      # ~9600 chars


def after_manage(num_ctx):
    kept_ctx, kept_predict = cfg.NUM_CTX, cfg.NUM_PREDICT
    cfg.NUM_CTX, cfg.NUM_PREDICT = num_ctx, 64
    messages = [{"role": "system", "content": "s"},
                {"role": "user", "content": "read it"},
                {"role": "assistant", "content": "done"},
                {"role": "user", "content": BIG}]
    try:
        asyncio.run(context.manage_context(messages))
    finally:
        cfg.NUM_CTX, cfg.NUM_PREDICT = kept_ctx, kept_predict
    return messages[3]["content"]

roomy = after_manage(65536)
check("a result that fits is left whole", roomy == BIG,
      f"{len(BIG)} -> {len(roomy)}")

squeezed = after_manage(2048)
check("a budget too small does trim it", len(squeezed) < len(BIG),
      f"{len(BIG)} -> {len(squeezed)}")
check("and it steps down no further than it must",
      len(squeezed) >= min(context._TRIM_STEPS),
      f"{len(squeezed)} vs floor {min(context._TRIM_STEPS)}")
check("the ceilings go loosest first",
      list(context._TRIM_STEPS) == sorted(context._TRIM_STEPS, reverse=True),
      str(context._TRIM_STEPS))

# ---------------------------------------------------------------------------
print("\n--- a window smaller than the system prompt is said, not compressed ---")
import contextlib, io                                              # noqa: E401,E402

kept_ctx = cfg.NUM_CTX
try:
    cfg.NUM_CTX = 12288
    check("one reply's room is capped at a quarter of a small window",
          context._get_ctx_budget() == int(12288 * 0.85) - 12288 // 4,
          str(context._get_ctx_budget()))
    cfg.NUM_CTX = 65536
    check("and is the whole NUM_PREDICT in a big one",
          context._get_ctx_budget() == int(65536 * 0.85) - cfg.NUM_PREDICT)

    cfg.NUM_CTX = 12288
    prompt = "tool description " * 3000            # far past the 12k budget
    messages = [{"role": "system", "content": prompt},
                {"role": "user", "content": "hi"}]
    summarised = []
    real_compress = context._compress_context

    async def spy(msgs):
        summarised.append(len(msgs))
        return False

    context._compress_context = spy
    context._too_small_warned = False
    drawn = io.StringIO()
    with contextlib.redirect_stdout(drawn):
        asyncio.run(context.manage_context(messages))
        asyncio.run(context.manage_context(messages))
finally:
    cfg.NUM_CTX = kept_ctx
    context._compress_context = real_compress
said = drawn.getvalue()
check("nothing is summarised: it could not make room", summarised == [], str(summarised))
check("the conversation is left as it was", messages[1]["content"] == "hi")
check("it says the window is too small, and what to raise it to",
      "too small" in said and "/context" in said and "limit approaching" not in said, said[:300])
check("once a session, not every turn", said.count("too small") == 1)
check("the size it suggests leaves real room",
      context.window_needed(7800) >= 16384 and context.window_needed(7800) & (context.window_needed(7800) - 1) == 0,
      str(context.window_needed(7800)))

print("\n--- a file that cannot be read is kept, not written over ---")
state = os.path.join(work, "state.json")
broken = '{"a": 1, "b": 2,}'
for text in (broken, '["a list, where a table goes"]'):
    with open(state, "w", encoding="utf-8") as handle:
        handle.write(text)
    kept = atomic.write_json(state, {"c": 3})
    check(f"{text[:20]!r}: the new file is written", json.load(open(state, encoding="utf-8")) == {"c": 3})
    check("and the old one is beside it, whole",
          bool(kept) and open(kept, encoding="utf-8").read() == text, repr(kept))
check("a second one does not replace the first",
      len([name for name in os.listdir(work) if name.startswith("state.json.unreadable")]) == 2,
      str(os.listdir(work)))
for text in ('{"fine": true}', "", '\ufeff{"fine": true}'):
    with open(state, "w", encoding="utf-8") as handle:
        handle.write(text)
    check(f"a file that reads is simply replaced: {text[:8]!r}", not atomic.write_json(state, {"c": 3}))
large = '{"a": "%s",}' % ("x" * 1_200_000)
with open(state, "w", encoding="utf-8") as handle:
    handle.write(large)
kept = atomic.write_json(state, {"c": 3})
check("however large it is", bool(kept) and os.path.getsize(kept) == len(large), repr(kept))
if os.name == "nt" or os.geteuid() == 0:
    print("  [skip] a file its owner may not read")
else:
    with open(state, "w", encoding="utf-8") as handle:
        handle.write('{"old": 1}')
    os.chmod(state, 0)
    try:
        atomic.write_json(state, {"c": 3})
        refused = False
    except OSError:
        refused = True
    os.chmod(state, 0o600)
    check("one that may not be read is not taken for damaged, and not replaced",
          refused and json.load(open(state, encoding="utf-8")) == {"old": 1})

print("\n--- a key saved in one session outlives another session ---")
AS_ONE = ("import sys; sys.path.insert(0, sys.argv[1]); from aetheris import providers as p; ")
root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def session_of_its_own(home, code):
    """A harness process that has read its providers and waits for a line before `code`."""
    env = {**os.environ, "AETHERIS_HOME": home, "AETHERIS_KEYRING": "off"}
    for name in ("OPENAI_API_KEY", "ANTHROPIC_API_KEY"):
        env.pop(name, None)
    started = subprocess.Popen(
        [sys.executable, "-c", AS_ONE + "p.load_state(); print('up', flush=True); input(); " + code, root],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, env=env)
    started.stdout.readline()
    return started


def go_on(started):
    started.communicate("\n", timeout=60)


def saved(home):
    with open(os.path.join(home, "providers.json"), encoding="utf-8") as handle:
        return json.load(handle)


home = tempfile.mkdtemp(prefix="durability-two-")
with open(os.path.join(home, "providers.json"), "w", encoding="utf-8") as handle:
    json.dump({"active": "ollama", "providers": {"anthropic": {"api_key": "sk-ant-old", "model": "a"}}}, handle)
first = session_of_its_own(home, "p.set_effort('high'); p.connect('ollama', model='m2'); p.set_effort('low')")
second = session_of_its_own(home, "p.connect('openai', model='gpt', api_key='sk-just-pasted'); "
                                  "p.forget_key('anthropic')")
go_on(second)
go_on(first)
now = saved(home)["providers"]
check("the key pasted in the other session is still there",
      now.get("openai", {}).get("api_key") == "sk-just-pasted", str(now))
check("the key deleted there stays deleted", "api_key" not in now.get("anthropic", {}), str(now))
check("and what this session changed is saved",
      now.get("ollama") == {"model": "m2", "effort": "low"}, str(now))

home = tempfile.mkdtemp(prefix="durability-live-")
with open(os.path.join(home, "providers.json"), "w", encoding="utf-8") as handle:
    json.dump({"active": "openai", "providers": {"openai": {"api_key": "sk-one", "model": "mine"}}}, handle)
first = session_of_its_own(home, "live = p.current(); p.set_effort('high'); "
                                 "print(live.model, live.settings.get('base_url'), live.settings['api_key']); "
                                 "p.set_window(9000); p.set_window(8000); print(p.current().model)")
second = session_of_its_own(home, "p.connect('openai', model='theirs', base_url='http://127.0.0.1:9', "
                                  "api_key='sk-two')")
go_on(second)
said = first.communicate("\n", timeout=60)[0].split()
check("what another session chose does not change the model in use here, nor where it is",
      said == ["mine", "None", "sk-one", "mine"], str(said))
now = saved(home)["providers"]["openai"]
check("and saving here does not take back what that one chose",
      (now.get("model"), now.get("base_url"), now.get("api_key")) == ("theirs", "http://127.0.0.1:9", "sk-two"),
      str(now))
check("while what was changed here is saved, each time",
      now.get("effort") == "high" and now.get("context") == {"mine": 8000}, str(now))

home = tempfile.mkdtemp(prefix="durability-first-")
first = session_of_its_own(home, "p.set_effort('high')")
go_on(session_of_its_own(home, "p.connect('openai', model='gpt', api_key='sk-just-pasted')"))
go_on(first)
check("a session that began with no file does not take back the provider chosen since",
      saved(home)["active"] == "openai", str(saved(home)))

home = tempfile.mkdtemp(prefix="durability-comma-")
text = '{"active": "openai", "providers": {"openai": {"api_key": "sk-keep-me"}},}'
with open(os.path.join(home, "providers.json"), "w", encoding="utf-8") as handle:
    handle.write(text)
go_on(session_of_its_own(home, "p.connect('ollama', model='m')"))
beside = [name for name in os.listdir(home) if name.startswith("providers.json.unreadable")]
check("one comma too many in providers.json does not cost the keys",
      len(beside) == 1 and "sk-keep-me" in open(os.path.join(home, beside[0]), encoding="utf-8").read(),
      str(os.listdir(home)))
check("and the copy is owner-only, as a file with keys in it is",
      os.name == "nt" or bool(beside) and os.stat(os.path.join(home, beside[0])).st_mode & 0o077 == 0)

print()
if failures:
    print(f"{len(failures)} FAILURE(S): {failures}")
    sys.exit(1)
print("durability checks passed")
