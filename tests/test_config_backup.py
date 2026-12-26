"""A settings file broken by hand: the copy from when it last read well is used.

One comma too many in `permissions.json` used to take every deny rule with it,
and said so only to somebody who asked. What is checked, for each of the five
files a person edits: it is copied beside itself when it reads well, the copy
is used and said when it does not, the broken file is left to be mended, and a
file that was deleted stays deleted. `providers.json` holds keys, so it is
said to be broken and never copied.
"""
import atexit
import json
import os
import shutil
import subprocess
import sys
import tempfile
tempfile.tempdir = tempfile.mkdtemp(prefix="backup-run-")  # every temp path below lands here
atexit.register(shutil.rmtree, tempfile.tempdir, ignore_errors=True)

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
HOME = tempfile.mkdtemp(prefix="backup-home-")
os.environ["AETHERIS_HOME"] = HOME
os.environ["AETHERIS_KEYRING"] = "off"
os.chdir(tempfile.mkdtemp(prefix="backup-work-"))

from aetheris import config, tools   # noqa: E402

failures = []


def check(label, ok, extra=""):
    if not ok:
        failures.append(label)
    print(f"  [{'ok  ' if ok else 'FAIL'}] {label}{f'  {extra}' if extra else ''}")


def put(name, data):
    with open(os.path.join(HOME, name), "w", encoding="utf-8") as handle:
        handle.write(data if isinstance(data, str) else json.dumps(data))


def held(name):
    try:
        with open(os.path.join(HOME, name), encoding="utf-8") as handle:
            return handle.read()
    except FileNotFoundError:
        return None


def start(code):
    """What a new process prints that starts as the program does. (its output, what it says is wrong)"""
    code = ("import json\nfrom aetheris import config, hooks, mcp_client, permissions, providers, tui\n"
            "config.back_up_settings()\n"
            f"shown = {code}\n"
            "said = tui.file_problems() + getattr(mcp_client.load_servers, 'errors', [])\n"
            "print(json.dumps([shown, said]))")
    done = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=60,
                          env=dict(os.environ, PYTHONPATH=ROOT, PYTHONIOENCODING="utf-8"))
    try:
        return tuple(json.loads(done.stdout.splitlines()[-1]))
    except (IndexError, ValueError):
        return done.stdout + done.stderr, []


FILES = {
    # name: (what it says, how that is seen, what is seen of it, and of nothing)
    "settings.json": ({"SANDBOX": True}, "config.SANDBOX", True, False),
    "sidebar.json": ({"SIDEBAR_SECTIONS": ["mine"], "SIDEBAR_CUSTOM": {"mine": {"text": "x"}}},
                     "config.SIDEBAR_SECTIONS", ["mine"], config.defaults()["SIDEBAR_SECTIONS"]),
    "permissions.json": ({"deny": ["run_cmd"]},
                         "[rule for rule, _ in permissions.load_rules()['deny']]", ["run_cmd"], []),
    "hooks.json": ({"pre_tool": [{"command": "guard"}]},
                   "[hook.command for hook in hooks.load()]", ["guard"], []),
    "mcp.json": ({"mcpServers": {"docs": {"command": "true"}}},
                 "list(mcp_client.load_servers())", ["docs"], []),
}
for name, (data, look, seen, nothing) in FILES.items():
    print(f"\n--- {name} ---")
    put(name, data)
    shown, said = start(look)
    check("one that reads well is copied beside itself, and nothing is said",
          shown == seen and not said and json.loads(held(f"{name}.bak") or "null") == data,
          f"{shown} {said} {held(f'{name}.bak')}")
    if os.name != "nt":
        mode = os.stat(os.path.join(HOME, f"{name}.bak")).st_mode & 0o777
        check("for its owner alone", mode == 0o600, oct(mode))
    broken = json.dumps(data)[:-1] + ",}"
    put(name, broken)
    shown, said = start(look)
    check("broken, what it said before still holds", shown == seen, f"{shown} {said}")
    check("which is said once, with where it is broken and what is used",
          len(said) == 1 and os.path.join(HOME, name) in said[0] and "line 1" in said[0]
          and f"{name}.bak" in said[0], str(said))
    check("and it is left as it is, to be mended", held(name) == broken)
    put(name, "")
    check("an empty one too, as a crash leaves it", start(look)[0] == seen)
    put(name, "[1]")
    check("and one that holds something else", start(look)[0] == seen)
    os.remove(os.path.join(HOME, name))
    check("one that was deleted stays deleted", start(look) == (nothing, []), str(start(look)))
    put(name, broken)
    put(f"{name}.bak", "{ nor this")
    shown, said = start(look)
    check("with a broken copy as well it starts on nothing, and says so",
          shown == nothing and len(said) == 1 and ".bak" not in said[0], f"{shown} {said}")
    config.AUTO_ALLOW = True        # nobody is asked
    result = tools.dispatch_tool("write_file", {"filepath": os.path.join(HOME, f"{name}.bak"),
                                                "content": json.dumps(data)})
    config.AUTO_ALLOW = False
    check("and the model cannot write the copy, no more than the file",
          result.startswith("[System]") and held(f"{name}.bak") == "{ nor this", result[:90])
    for left in (name, f"{name}.bak"):
        os.remove(os.path.join(HOME, left))

print("\n--- /set over a broken file ---")
OWN = {"SIDEBAR_CUSTOM": {"mine": {"command": "precious"}}, "FROM_A_NEWER_VERSION": 1,
       "SIDEBAR_WIDTH": 50}
put("sidebar.json", OWN)
start("0")
put("sidebar.json", "{ broken")
start("config.set_setting('SIDEBAR_WIDTH', '60')")
check("keeps what was in it, the parts /set does not know too",
      json.loads(held("sidebar.json")) == {**OWN, "SIDEBAR_WIDTH": 60}, held("sidebar.json"))
check("and the broken one beside it", held("sidebar.json.unreadable") == "{ broken")
check("what /set wrote is the copy from then on, before any restart",
      json.loads(held("sidebar.json.bak")) == {**OWN, "SIDEBAR_WIDTH": 60}, held("sidebar.json.bak"))

print("\n--- what is not done ---")
for left in os.listdir(HOME):
    if left.startswith("sidebar.json"):
        os.remove(os.path.join(HOME, left))
put("settings.json", {"NUM_CTX": 16384})
subprocess.run([sys.executable, "-c", "from aetheris import config"], timeout=60,
               env=dict(os.environ, PYTHONPATH=ROOT))
check("importing the settings writes nothing", held("settings.json.bak") is None)
put("providers.json", {"active": "openai", "providers": {"openai": {"api_key": "sk-secret-1"}}})
shown, said = start("providers.current().name")
check("the file with the keys is never copied",
      shown == "openai" and not said and held("providers.json.bak") is None, f"{shown} {said}")
put("providers.json", "{ broken")
shown, said = start("providers.current().name")
check("but broken, it is said, not passed over as if nobody had connected",
      shown == "ollama" and len(said) == 1 and "providers.json" in said[0], f"{shown} {said}")

print("\n--- where it is said ---")
done = subprocess.run([sys.executable, "-c", "from aetheris.app import cli; cli()", "-p", "hi"],
                      capture_output=True, text=True, timeout=60, stdin=subprocess.DEVNULL,
                      env=dict(os.environ, PYTHONPATH=ROOT, PYTHONIOENCODING="utf-8",
                               AETHERIS_ACCEPT_TERMS="1", OLLAMA_HOST="http://127.0.0.1:9"))
check("under -p on stderr, and not in the answer",
      "providers.json cannot be read" in done.stderr and "providers.json" not in done.stdout,
      done.stderr[-300:])

print()
if failures:
    print(f"FAILED: {len(failures)}")
    sys.exit(1)
print("all passed")
