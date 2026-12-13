"""Instructions files: the person's own, and one per directory up to the repository root.

A terminal opened in a subdirectory used to see only that directory's
AGENTS.md, and there was no file for how the person works in every project.
"""
import atexit
import os
import shutil
import subprocess
import sys
import tempfile
tempfile.tempdir = tempfile.mkdtemp(prefix="instructions-run-")  # every temp path below lands here
atexit.register(shutil.rmtree, tempfile.tempdir, ignore_errors=True)

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
HOME = tempfile.mkdtemp(prefix="instructions-home-")
os.environ["AETHERIS_HOME"] = HOME
from aetheris import systemprompt   # noqa: E402

failures = []


def check(label, ok, extra=""):
    if not ok:
        failures.append(label)
    print(f"  [{'ok  ' if ok else 'FAIL'}] {label}{f'  {extra}' if extra else ''}")


def write(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as handle:
        handle.write(text)


origin = os.getcwd()
repo = os.path.realpath(tempfile.mkdtemp(prefix="instructions-repo-"))
subprocess.run(["git", "init", "-q", repo], check=True)
deep = os.path.join(repo, "src", "pkg")
os.makedirs(deep)
write(os.path.join(repo, "AGENTS.md"), "ROOT RULE: tabs never")
write(os.path.join(repo, "src", "pkg", "CLAUDE.md"), "PKG RULE: keep it pure")
write(os.path.join(repo, "src", "pkg", "AGENTS.md"), "NOT READ: CLAUDE.md is not first")

print("--- a subdirectory sees the repository's file too ---")
os.chdir(deep)
found = systemprompt.context_files()
check("the root's file and the directory's are both found",
      [p for _, p in found] == [os.path.join(repo, "AGENTS.md"),
                                os.path.join(deep, "AGENTS.md")], str(found))
text = systemprompt.load_context_file()
check("the broadest comes first, the nearest last",
      0 <= text.find("ROOT RULE") < text.find("NOT READ"), text)
check("each is labelled with where it came from",
      f"PROJECT CONVENTIONS ({os.path.join('..', '..', 'AGENTS.md')})" in text, text)

print("\n--- one file per directory, in the documented order ---")
os.remove(os.path.join(deep, "AGENTS.md"))
text = systemprompt.load_context_file()
check("with AGENTS.md gone, the directory's CLAUDE.md is read", "PKG RULE" in text, text)
os.remove(os.path.join(deep, "CLAUDE.md"))
os.makedirs(os.path.join(deep, "CONVENTIONS.md"))
check("a directory named like one is not a file", "CONVENTIONS" not in "".join(
    p for _, p in systemprompt.context_files() if p.startswith(deep)))
os.rmdir(os.path.join(deep, "CONVENTIONS.md"))

print("\n--- the person's own file goes into every project ---")
write(os.path.join(HOME, "AGENTS.md"), "MY RULE: answer in Korean")
found = systemprompt.context_files()
check("it is first", found and found[0] == ("yours", os.path.join(HOME, "AGENTS.md")),
      str(found))
text = systemprompt.load_context_file()
check("and said to be the user's own", "USER'S OWN INSTRUCTIONS" in text
      and text.find("MY RULE") < text.find("ROOT RULE"), text)

print("\n--- outside a repository, only the current directory ---")
plain = os.path.realpath(tempfile.mkdtemp(prefix="instructions-plain-"))
write(os.path.join(plain, "AGENTS.md"), "PLAIN RULE")
inner = os.path.join(plain, "inner")
os.makedirs(inner)
os.chdir(inner)
check("a parent outside any repository is not read",
      "PLAIN RULE" not in systemprompt.load_context_file())
os.chdir(plain)
check("the current directory's is", "PLAIN RULE" in systemprompt.load_context_file())

print("\n--- a huge file is cut, an empty one is skipped ---")
write(os.path.join(plain, "AGENTS.md"), "x" * (systemprompt.CONTEXT_FILE_MAX_CHARS + 500))
text = systemprompt.load_context_file()
check("cut at the ceiling, and says so",
      "cut here" in text and text.count("x") <= systemprompt.CONTEXT_FILE_MAX_CHARS + 5)
write(os.path.join(plain, "AGENTS.md"), "   \n")
os.remove(os.path.join(HOME, "AGENTS.md"))
check("an empty file adds nothing", systemprompt.load_context_file() == "")

print("\n--- Claude Code's places, and @imports ---")
cc = os.path.realpath(tempfile.mkdtemp(prefix="instructions-cc-"))
subprocess.run(["git", "init", "-q", cc], check=True)
os.chdir(cc)
write(os.path.join(cc, ".claude", "CLAUDE.md"),
      "DOTCLAUDE RULE\nSee @../docs/style.md and `@docs/not-this.md`, mail me@docs.example.\n"
      "```\n@docs/fenced.md\n```\nOutside: @/etc/hostname and @../escape.md")
write(os.path.join(cc, "CLAUDE.local.md"), "LOCAL RULE")
write(os.path.join(cc, "docs", "style.md"), "STYLE RULE, and @deeper.md")
write(os.path.join(cc, "docs", "deeper.md"), "DEEPER RULE, back to @style.md")
for name in ("not-this.md", "fenced.md"):
    write(os.path.join(cc, "docs", name), "MUST NOT APPEAR")
write(os.path.join(os.path.dirname(cc), "escape.md"), "ESCAPED")
text = systemprompt.load_context_file()
check(".claude/CLAUDE.md is read where there is no CLAUDE.md", "DOTCLAUDE RULE" in text, text[:200])
check("and CLAUDE.local.md beside it", "LOCAL RULE" in text)
from aetheris import config   # noqa: E402
config.READ_CLAUDE_MD = False
off = systemprompt.load_context_file()
config.READ_CLAUDE_MD = True
check("READ_CLAUDE_MD off reads neither", "DOTCLAUDE RULE" not in off and "LOCAL RULE" not in off,
      off[:120])
check("an @import is followed, relative to its file, and its own import too",
      "STYLE RULE" in text and "DEEPER RULE" in text and text.count("STYLE RULE") == 1, text)
check("not inside backticks or a fenced block, nor an email address",
      "MUST NOT APPEAR" not in text)
check("and a project's file imports nothing from outside the project",
      "ESCAPED" not in text and open("/etc/hostname").read().strip() not in text
      if os.path.isfile("/etc/hostname") else "ESCAPED" not in text)
write(os.path.join(HOME, "AGENTS.md"), "MINE: see @" + os.path.join(os.path.dirname(cc), "escape.md"))
check("the person's own file may import from anywhere",
      "ESCAPED" in systemprompt.load_context_file())
from aetheris import providers   # noqa: E402
write(os.path.join(HOME, "AGENTS.md"), "MINE: @" + providers.CONFIG_PATH)
write(providers.CONFIG_PATH, '{"providers": {"x": {"api_key": "sk-secret-zz"}}}') \
    if not os.path.exists(providers.CONFIG_PATH) else None
check("but never the harness's key file", "sk-secret" not in systemprompt.load_context_file()
      and "Imported by it (" + os.path.realpath(providers.CONFIG_PATH) not in
      systemprompt.load_context_file())
os.remove(os.path.join(HOME, "AGENTS.md"))

print("\n--- a cloned instructions file cannot be a link to a file outside ---")
outside = os.path.realpath(tempfile.mkdtemp(prefix="instructions-outside-"))
write(os.path.join(outside, "id_rsa"), "PRIVATE KEY TEXT")
linked = os.path.realpath(tempfile.mkdtemp(prefix="instructions-linked-"))
subprocess.run(["git", "init", "-q", linked], check=True)
for name in ("CLAUDE.md", "CLAUDE.local.md"):
    os.symlink(os.path.join(outside, "id_rsa"), os.path.join(linked, name))
write(os.path.join(linked, "kept.md"), "KEPT RULE")
os.symlink(os.path.join(linked, "kept.md"), os.path.join(linked, "AGENTS.md"))
os.chdir(linked)
text = systemprompt.load_context_file()
check("a symlinked CLAUDE.md or CLAUDE.local.md pointing outside is not read",
      "PRIVATE KEY TEXT" not in text, text[:200])
os.remove(os.path.join(linked, "CLAUDE.md"))
check("a link that stays inside the project still is",
      "KEPT RULE" in systemprompt.load_context_file())

print("\n--- imports are capped in total, not only per file ---")
fan = os.path.realpath(tempfile.mkdtemp(prefix="instructions-fan-"))
subprocess.run(["git", "init", "-q", fan], check=True)
write(os.path.join(fan, "AGENTS.md"), "\n".join(f"@f{i}.md" for i in range(200)))
for i in range(200):
    write(os.path.join(fan, f"f{i}.md"), "x" * 19000)
os.chdir(fan)
text = systemprompt.load_context_file()
check("two hundred large imports do not all reach the system prompt",
      len(text) <= systemprompt.IMPORT_MAX_CHARS + 2 * systemprompt.CONTEXT_FILE_MAX_CHARS,
      f"{len(text)} characters")
check("and the cut is said", "imports skipped" in text)

print("\n--- a repository at the home folder does not make home the project ---")
dotfiles = os.path.realpath(tempfile.mkdtemp(prefix="instructions-dotfiles-"))
subprocess.run(["git", "init", "-q", dotfiles], check=True)
write(os.path.join(dotfiles, ".ssh", "id_rsa"), "DOTFILES KEY")
download = os.path.join(dotfiles, "dl", "proj")
write(os.path.join(download, "CLAUDE.md"), "PROJ RULE @../../.ssh/id_rsa")
os.chdir(download)
saved_home = {key: os.environ.get(key) for key in ("HOME", "USERPROFILE")}
os.environ["HOME"] = os.environ["USERPROFILE"] = dotfiles   # Windows reads USERPROFILE
try:
    text = systemprompt.load_context_file()
finally:
    for key, value in saved_home.items():
        if value is None:
            os.environ.pop(key, None)
        else:
            os.environ[key] = value
check("a project inside a home-folder repository imports nothing from the rest of home",
      "PROJ RULE" in text and "DOTFILES KEY" not in text, text[:200])

os.chdir(origin)
print()
if failures:
    print(f"{len(failures)} FAILURE(S): {failures}")
    sys.exit(1)
print("instructions checks passed")
