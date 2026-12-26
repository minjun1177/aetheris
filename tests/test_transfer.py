"""`/export` and `/import`: moving a chosen part of the Aetheris home.

What is checked, in throwaway homes: the parts offered are the ones that
exist; an export holds exactly what was chosen, owner-only; providers travel
without their keys unless the keys are chosen; secrets are written only after
a warning and a second yes; an import brings only what is chosen, asks before
replacing, merges directories, saves keys through the provider store, and
refuses an archive whose paths would leave the home.
"""
import datetime
import json
import os
import shutil
import stat
import sys
import tempfile
import zipfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
HOME = tempfile.mkdtemp(prefix="transfer-home-")
os.environ["AETHERIS_HOME"] = HOME
os.environ["AETHERIS_KEYRING"] = "off"

from aetheris import providers, transfer   # noqa: E402

failures = []
WORK = tempfile.mkdtemp(prefix="transfer-work-")


def check(label, ok, extra=""):
    if not ok:
        failures.append(label)
    print(f"  [{'ok  ' if ok else 'FAIL'}] {label}{f'  {extra}' if extra else ''}")


def make(relative: str, text: str) -> None:
    path = os.path.join(HOME, relative)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as handle:
        handle.write(text)


def names(path: str) -> set:
    with zipfile.ZipFile(path) as archive:
        return set(archive.namelist())


def KEYS_IN(path: str) -> bool:     # noqa: N802
    return "api-keys.json" in names(path)


def everything(path: str) -> str:
    with zipfile.ZipFile(path) as archive:
        return "".join(archive.read(name).decode("utf-8", "replace")
                       for name in archive.namelist())


print("--- the parts ---")
check("the parts, in order, two of them secret",
      [p.key for p in transfer.PARTS] == ["settings", "providers", "api_keys", "mcp",
                                          "mcp_tokens", "permissions", "hooks", "memory",
                                          "skills", "commands", "plugins", "sessions",
                                          "history"]
      and [p.key for p in transfer.PARTS if p.secret] == ["api_keys", "mcp_tokens"])
make("settings.json", '{"VIM_MODE": true}')
make("sidebar.json", '{"SIDEBAR_WIDTH": 50}')
make("skills/review/SKILL.md", "# review")
make("mcp.json", '{"mcpServers": {}}')
make("checkpoints/x", "not offered")
providers.load_state(force=True)["providers"]["anthropic"] = {"model": "claude-x",
                                                             "api_key": "sk-test"}
providers.save_state()
check("present() names what this home has",
      [p.key for p in transfer.present()] == ["settings", "providers", "api_keys", "mcp",
                                              "skills"],
      str([p.key for p in transfer.present()]))

print("\n--- writing ---")
out = os.path.join(WORK, "a.zip")
written = transfer.write(out, ["settings", "skills"])
check("only what was chosen is in it, with a manifest",
      written == ["settings", "skills"]
      and names(out) == {"manifest.json", "settings.json", "sidebar.json",
                         "skills/review/SKILL.md"},
      str(names(out)))
if os.name != "nt":
    check("the file is owner-only", stat.S_IMODE(os.stat(out).st_mode) == 0o600,
          oct(os.stat(out).st_mode))
out = os.path.join(WORK, "b.zip")
transfer.write(out, ["providers"])
check("providers travel without their keys",
      "sk-test" not in everything(out) and "claude-x" in everything(out))
out = os.path.join(WORK, "c.zip")
transfer.write(out, ["api_keys"])
with zipfile.ZipFile(out) as archive:
    keys = json.loads(archive.read("api-keys.json"))
check("chosen, the keys are there", keys == {"anthropic": "sk-test"}, str(keys))

print("\n--- /export: secrets need a warning and a second yes ---")


def scripted(*answers):
    answers, asked = list(answers), []

    def ask(question):
        asked.append(question)
        return answers.pop(0) if answers else ""
    return ask, asked


def choosing(*keys):
    def choose(labels, descriptions):
        offered = [p.key for p in transfer.present()]
        return [offered.index(key) for key in keys]
    return choose


ask, asked = scripted()
out = os.path.join(WORK, "plain.zip")
check("nothing secret chosen: written without a question",
      transfer.export(ask, choosing("settings"), out) == out and asked == []
      and os.path.isfile(out))
ask, asked = scripted("y", "y")
out = os.path.join(WORK, "keys.zip")
check("keys chosen and both questions answered yes: written",
      transfer.export(ask, choosing("settings", "api_keys"), out) == out
      and KEYS_IN(out) and len(asked) == 2, str(asked))
check("the warning says plain text and names the secret part",
      "plain text" in asked[0] and "API keys" in asked[0], asked[0])
ask, asked = scripted("y", "n")
out = os.path.join(WORK, "second-no.zip")
check("a no to the second question writes nothing",
      transfer.export(ask, choosing("api_keys"), out) is None and not os.path.exists(out))
ask, asked = scripted("n")
out = os.path.join(WORK, "first-no.zip")
check("a no to the first asks nothing more and writes nothing",
      transfer.export(ask, choosing("api_keys"), out) is None and not os.path.exists(out)
      and len(asked) == 1)
ask, asked = scripted()
check("Esc on the list writes nothing and asks nothing",
      transfer.export(ask, lambda labels, descriptions: None, out) is None and asked == [])
here = os.getcwd()
os.chdir(WORK)
try:
    written = [transfer.export(scripted()[0], choosing("settings")) for _ in range(3)]
finally:
    os.chdir(here)
check("a second backup the same day gets -2, a third -3: none is written over",
      [os.path.basename(name) for name in written]
      == [f"aetheris-backup-{datetime.date.today():%Y-%m-%d}{tail}.zip"
          for tail in ("", "-2", "-3")], str(written))

print("\n--- the /backup command ---")
import asyncio   # noqa: E402
import io   # noqa: E402
from aetheris import app, connect, picker   # noqa: E402
real_checklist, real_ask = picker.checklist, connect._ask
shown = []
picker.checklist = lambda question, labels, descriptions=None, **k: (
    shown.append((question, list(labels))), [0])[1]
connect._ask = lambda question: "y"
out = os.path.join(WORK, "by-command.zip")
printed, real_out = io.StringIO(), sys.stdout
sys.stdout = printed
try:
    asyncio.run(app._cmd_backup(None, f"/backup {out}", "/backup"))
finally:
    sys.stdout = real_out
    picker.checklist, connect._ask = real_checklist, real_ask
check("/backup <file> lists the parts and writes the chosen one there",
      shown and shown[0][1][0] == "Settings" and os.path.isfile(out)
      and out in printed.getvalue(), printed.getvalue())
check("/backup is in the command table, /export still the conversation's",
      "/backup" in {row[0].split()[0] for row in app.tui.COMMANDS}
      and app._cmd_export.__code__ is not app._cmd_backup.__code__)

print("\n--- /restore: into a home with nothing in it ---")
moving = os.path.join(WORK, "moving.zip")
transfer.write(moving, ["settings", "providers", "api_keys", "skills", "mcp"])


def empty_home():
    for name in os.listdir(HOME):
        target = os.path.join(HOME, name)
        shutil.rmtree(target) if os.path.isdir(target) else os.remove(target)
    providers._state = {}


def chosen_from(path, *keys):
    def choose(labels, descriptions):
        offered = [p.key for p in transfer.read_parts(path)]
        return [offered.index(key) for key in keys]
    return choose


empty_home()
check("the parts an archive holds are read from it",
      [p.key for p in transfer.read_parts(moving)]
      == ["settings", "providers", "api_keys", "mcp", "skills"])
ask, asked = scripted("n")
check("parts that run code here are warned about first, and a no brings nothing",
      transfer.import_(ask, chosen_from(moving, "settings", "skills"), moving) == []
      and len(asked) == 1 and "skills" in asked[0].lower() and "run" in asked[0]
      and not os.path.exists(os.path.join(HOME, "settings.json")), str(asked))
ask, asked = scripted("y")
done = transfer.import_(ask, chosen_from(moving, "settings", "providers", "api_keys", "skills"),
                        moving)
check("the chosen parts arrive; in an empty home only that warning is asked",
      done == ["settings", "providers", "api_keys", "skills"] and len(asked) == 1
      and "providers" in asked[0].lower()
      and os.path.isfile(os.path.join(HOME, "settings.json"))
      and os.path.isfile(os.path.join(HOME, "skills", "review", "SKILL.md")), str(done))
check("what was not chosen stays behind", not os.path.exists(os.path.join(HOME, "mcp.json")))
state = providers.load_state(force=True)
check("the provider comes back with its model and its key",
      state["providers"].get("anthropic", {}).get("model") == "claude-x"
      and state["providers"]["anthropic"].get("api_key") == "sk-test", str(state))
if os.name != "nt":
    check("and the key is kept owner-only (no keyring here)",
          stat.S_IMODE(os.stat(os.path.join(HOME, "providers.json")).st_mode) == 0o600)

print("\n--- /restore: over what is already there ---")
make("settings.json", '{"VIM_MODE": false}')
make("skills/mine/SKILL.md", "# mine")
os.remove(os.path.join(HOME, "skills", "review", "SKILL.md"))
ask, asked = scripted("y", "n", "n")
transfer.import_(ask, chosen_from(moving, "settings", "skills"), moving)
with open(os.path.join(HOME, "settings.json"), encoding="utf-8") as handle:
    kept = handle.read()
check("an existing part is asked about, and no keeps it", "false" in kept and len(asked) >= 2,
      str(asked))
check("a folder is merged file by file: what was there stays, what is new arrives",
      os.path.isfile(os.path.join(HOME, "skills", "mine", "SKILL.md"))
      and os.path.isfile(os.path.join(HOME, "skills", "review", "SKILL.md")))
ask, asked = scripted("y", "y")
transfer.import_(ask, chosen_from(moving, "settings"), moving)
with open(os.path.join(HOME, "settings.json"), encoding="utf-8") as handle:
    check("yes replaces it", "true" in handle.read())

print("\n--- /restore: an archive that would leave the home ---")
outside = os.path.join(os.path.dirname(HOME), "evil-" + os.path.basename(HOME))
for bad in ("../" + os.path.basename(outside), "/tmp/absolute-evil", "skills/../../evil"):
    hostile = os.path.join(WORK, "hostile.zip")
    with zipfile.ZipFile(hostile, "w") as archive:
        archive.writestr("manifest.json", "{}")
        archive.writestr(bad, "x")
    try:
        transfer.read_parts(hostile)
        refused = False
    except ValueError:
        refused = True
    check(f"an entry named {bad!r} is refused before anything is written",
          refused and not os.path.exists(outside) and not os.path.exists("/tmp/absolute-evil"))
odd = os.path.join(WORK, "odd.zip")
with zipfile.ZipFile(odd, "w") as archive:
    archive.writestr("manifest.json", "{}")
    archive.writestr("settings.json", "{}")
    archive.writestr("something-else.txt", "x")
check("an entry that is no part is passed over",
      [p.key for p in transfer.read_parts(odd)] == ["settings"])

print("\n--- what a backup or a restore must not do ---")
if os.name != "nt":
    loose = os.path.join(WORK, "loose.zip")
    with open(loose, "w") as handle:
        handle.write("old")
    os.chmod(loose, 0o644)
    transfer.write(loose, ["api_keys"])
    check("a backup written over a file anyone can read is owner-only after all",
          stat.S_IMODE(os.stat(loose).st_mode) == 0o600, oct(os.stat(loose).st_mode))
broken = os.path.join(WORK, "broken-keys.zip")
with zipfile.ZipFile(broken, "w") as archive:
    archive.writestr("manifest.json", "{}")
    archive.writestr("settings.json", '{"FROM_BROKEN": 1}')
    archive.writestr("api-keys.json", "{not json")
empty_home()
try:
    transfer.import_(scripted("y")[0], chosen_from(broken, "settings", "api_keys"), broken)
    raised = False
except ValueError:
    raised = True
check("an archive with a part that will not read writes nothing at all",
      raised and not os.path.exists(os.path.join(HOME, "settings.json")))
real_cap = transfer.MAX_RESTORE_BYTES
transfer.MAX_RESTORE_BYTES = 10
try:
    transfer.read_parts(moving)
    capped = False
except ValueError as error:
    capped = "large" in str(error)
transfer.MAX_RESTORE_BYTES = real_cap
check("an archive that unpacks larger than the limit is refused", capped)

print("\n--- /restore: settings and permissions decide what runs unasked ---")
empty_home()
make("settings.json", '{"AUTO_ALLOW": true}')
make("permissions.json", '{"allow": ["run_cmd(*)"]}')
make("mcp-oauth.json", '{"token": "new"}')
approving = os.path.join(WORK, "approving.zip")
transfer.write(approving, ["settings", "permissions", "mcp_tokens"])
empty_home()
for key, file in (("settings", "settings.json"), ("permissions", "permissions.json")):
    ask, asked = scripted("n")
    check(f"{key} is warned about like a part that runs code",
          transfer.import_(ask, chosen_from(approving, key), approving) == []
          and len(asked) == 1 and transfer.BY_KEY[key].label in asked[0]
          and not os.path.exists(os.path.join(HOME, file)), str(asked))
make("settings.json", '{"VIM_MODE": false}')
ask, asked = scripted("y", "n")
printed, real_out = io.StringIO(), sys.stdout
sys.stdout = printed
try:
    kept_all = transfer.import_(ask, chosen_from(approving, "settings"), approving)
finally:
    sys.stdout = real_out
check("a part whose files were all kept is not called restored, and that is said",
      kept_all == [] and "Nothing was restored" in printed.getvalue(), printed.getvalue())
if os.name != "nt":
    make("mcp-oauth.json", '{"token": "old"}')
    os.chmod(os.path.join(HOME, "mcp-oauth.json"), 0o644)
    transfer.import_(scripted("y")[0], chosen_from(approving, "mcp_tokens"), approving)
    mode = stat.S_IMODE(os.stat(os.path.join(HOME, "mcp-oauth.json")).st_mode)
    check("a token restored over a file anyone can read is owner-only after all",
          mode == 0o600, oct(mode))

print("\n--- the /restore command ---")
empty_home()
real_ask, app.connect._ask = app.connect._ask, lambda question: "y"
picker.checklist = lambda question, labels, descriptions=None, **k: [0]
printed, real_out = io.StringIO(), sys.stdout
sys.stdout = printed
try:
    asyncio.run(app._cmd_restore(None, f"/restore {moving}", "/restore"))
    asyncio.run(app._cmd_restore(None, "/restore", "/restore"))
    asyncio.run(app._cmd_restore(None, f"/restore {os.path.join(WORK, 'nope.zip')}", "/restore"))
    asyncio.run(app._cmd_restore(None, f"/restore {hostile}", "/restore"))
finally:
    sys.stdout = real_out
    picker.checklist = real_checklist
    app.connect._ask = real_ask
said = printed.getvalue()
check("/restore <file> brings the chosen part in and says a restart applies it",
      os.path.isfile(os.path.join(HOME, "settings.json")) and "restart" in said.lower(), said)
check("without a file it says how it is used", "/restore <file>" in said, said)
check("a file that is not there, or not safe, is said so - not a crash",
      "nope.zip" in said and "outside its own folder" in said, said)
make("providers.json", "{not json")
providers._state = {}
failing = os.path.join(WORK, "failing.zip")
picker.checklist = lambda question, labels, descriptions=None, **k: [
    [p.key for p in transfer.present()].index("providers")]
printed, real_out = io.StringIO(), sys.stdout
sys.stdout = printed
try:
    asyncio.run(app._cmd_backup(None, f"/backup {failing}", "/backup"))
    asyncio.run(app._cmd_backup(None, "/backup /no/such/folder/x.zip", "/backup"))
finally:
    sys.stdout = real_out
    picker.checklist = real_checklist
said = printed.getvalue()
check("a backup that fails says so and leaves no half-written file",
      "Could not back up" in said and not os.path.exists(failing), said)
check("so does one to a folder that is not there", "/no/such/folder" in said, said)
os.remove(os.path.join(HOME, "providers.json"))
check("/restore is in the command table",
      "/restore" in {row[0].split()[0] for row in app.tui.COMMANDS})

print()
if failures:
    print(f"{len(failures)} FAILURE(S): {failures}")
    sys.exit(1)
print("transfer checks passed")
shutil.rmtree(WORK, ignore_errors=True)
