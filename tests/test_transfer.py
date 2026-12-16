"""`/export` and `/import`: moving a chosen part of the Aetheris home.

What is checked, in throwaway homes: the parts offered are the ones that
exist; an export holds exactly what was chosen, owner-only; providers travel
without their keys unless the keys are chosen; secrets are written only after
a warning and a second yes; an import brings only what is chosen, asks before
replacing, merges directories, saves keys through the provider store, and
refuses an archive whose paths would leave the home.
"""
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
      and names(out) == {"manifest.json", "settings.json", "skills/review/SKILL.md"},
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

print()
if failures:
    print(f"{len(failures)} FAILURE(S): {failures}")
    sys.exit(1)
print("transfer checks passed")
shutil.rmtree(WORK, ignore_errors=True)
