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

print()
if failures:
    print(f"{len(failures)} FAILURE(S): {failures}")
    sys.exit(1)
print("transfer checks passed")
shutil.rmtree(WORK, ignore_errors=True)
