"""`/update`, and the once-a-day look for a newer version.

Nothing may be installed without a yes, and the wrong way to upgrade is worse
than none: pip into a git checkout's interpreter installs a second copy beside
the one being edited. What is checked: versions compare as numbers, the check
runs at most once a day and says so once, `/update` asks before running
anything, runs the command for how this copy was installed, and reports a
failure with its output. PyPI and the installer are both stood in for.
"""
import atexit
import builtins
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
tempfile.tempdir = tempfile.mkdtemp(prefix="update-run-")  # every temp path below lands here
atexit.register(shutil.rmtree, tempfile.tempdir, ignore_errors=True)

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ["AETHERIS_HOME"] = tempfile.mkdtemp(prefix="update-home-")

from aetheris import __version__, config, paths, update   # noqa: E402

failures = []


def check(label, ok, extra=""):
    if not ok:
        failures.append(label)
    print(f"  [{'ok  ' if ok else 'FAIL'}] {label}{f'  {extra}' if extra else ''}")


def said_by(function, *args):
    lines, original = [], builtins.print
    builtins.print = lambda *a, **k: lines.append(" ".join(str(x) for x in a))
    try:
        function(*args)
    finally:
        builtins.print = original
    return "\n".join(lines)


print("--- versions ---")
check("compared as numbers, not text", update.newer("1.10.0", "1.9.0"))
check("the same is not newer", not update.newer("1.1.0", "1.1.0"))
check("older is not newer", not update.newer("1.0.9", "1.1.0"))
check("a pre-release suffix keeps its number", update.newer("2.0.0rc1", "1.9.9"))
check("nothing found is not newer", not update.newer(""))
check("the release is newer than its pre-release", update.newer("2.0.0", "2.0.0rc1"))
check("and the pre-release is not newer than the release",
      not update.newer("2.0.0rc1", "2.0.0"))
check("1.1 and 1.1.0 are the same release",
      not update.newer("1.1.0", "1.1") and not update.newer("1.1", "1.1.0"))
check("a post-release comes after the release", update.newer("1.1.0.post1", "1.1.0"))

print("\n--- /changelog: down to the version that is running ---")
LOG = """# Changelog

Words about it.

## Compatibility

A promise.

## Unreleased

- soon

## 1.10.0 - 2027-01-01

- ten

## 1.9.0 - 2026-12-01

- nine

## 1.8.0 - 2026-11-01

- eight
"""
kept = update.since(LOG, "1.9.0")
check("what is newer, then this version's own, and no older",
      [word in kept for word in ("soon", "ten", "nine", "eight")] == [True, True, True, False], kept)
check("nor the rule between two of them",
      "---" not in update.since(LOG.replace("## 1.9.0", "---\n\n## 1.9.0"), "1.9.0"))
check("without the pages that are not a version", "promise" not in kept and "Words" not in kept, kept)
check("a version the log does not have shows what is newer than it",
      "nine" in update.since(LOG, "1.8.5") and "eight" not in update.since(LOG, "1.8.5"))
RELEASED = LOG.replace("## Unreleased\n\n- soon\n\n", "")
check("and one newer than all of it, the newest there is",
      "ten" in update.since(RELEASED, "3.0") and "nine" not in update.since(RELEASED, "3.0"))
with open(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "CHANGELOG.md"),
          encoding="utf-8") as handle:
    kept = update.since(handle.read())
check("this repository's own is read that way",
      f"## {__version__} " in kept and "## Compatibility" not in kept and kept.count("\n## ") <= 2,
      str([row for row in kept.splitlines() if row.startswith("## ")]))

import requests                                # noqa: E402
real_get, real_kind = requests.get, update.how_installed
asked_for, offline = [], False


def answer(url, timeout):
    asked_for.append(url)
    if offline:
        raise requests.ConnectionError("no network")
    return type("Response", (), {"content": LOG.replace("soon", "곧").encode("utf-8"),
                                 "raise_for_status": lambda self: None})()


requests.get = answer
update.how_installed = lambda: ("git", [])
said = said_by(update.changelog)
check("it opens as every other report does: a title and a rule under it",
      said.split("\n")[1].startswith(f"  {config.S.BOLD}{config.S.ACCENT}Changelog{config.S.R}")
      and "─────" in said.split("\n")[2] and f"this is {__version__}" in said.split("\n")[1], said[:200])
check("a checkout reads its own file", "/changelog" in said and len(said) > 2000 and not asked_for)
update.how_installed = lambda: ("pipx", [])
LOG = LOG.replace("- ten", "- ten `/plugin\n  add` words")
said = said_by(update.changelog)
check("an entry is one line again, so code that was cut in two is still code",
      "/plugin add" in said and "`" not in said, said)
LOG = LOG.replace("- nine", "- " + "nine " * 60)
said = re.sub(r"\x1b\[[0-9;]*m", "", said_by(update.changelog))
check("and is wrapped to the window between words",
      max(map(len, said.splitlines())) <= config.tw() and said.split().count("nine") == 60, said)
check("an installed copy asks GitHub, and reads it as UTF-8",
      set(asked_for) == {update.CHANGELOG_URL} and "곧" in said, said)
real_log = LOG
for LOG in ("<html>Sign in to this network</html>", "## \n\nodd\n", ""):
    said = said_by(update.changelog)
    check(f"an answer that is no changelog is not shown as one: {LOG[:20]!r}",
          "Could not read" in said and "newest first" not in said, said)
LOG, offline = real_log, True
said = said_by(update.changelog)
check("with no network it says so, and where to read it",
      "no network" in said and update.CHANGELOG_PAGE in said, said)
requests.get, update.how_installed = real_get, real_kind

print("\n--- the daily check ---")
asked = []
real_latest = update.latest
update.latest = lambda timeout=update.CHECK_TIMEOUT: asked.append(1) or "99.0.0"
try:
    update._check()
    check("asks PyPI when it never has", asked == [1])
    with open(update.STATE_FILE, encoding="utf-8") as handle:
        check("and writes down what it found", json.load(handle)["latest"] == "99.0.0")
    update._found = ""
    update._check()
    check("not again the same day - the answer written down is used",
          asked == [1] and update._found == "99.0.0")
    first = said_by(update.announce)
    again = said_by(update.announce)
    check("says so once", "99.0.0" in first and "/update" in first and again == "", first)
    with open(update.STATE_FILE, "w", encoding="utf-8") as handle:
        json.dump({"checked": time.time() - update.CHECK_EVERY - 1, "latest": "0.1"}, handle)
    update._found = ""
    update._check()
    check("a day later it asks again", asked == [1, 1] and update._found == "99.0.0")
    update.latest = lambda timeout=0: (_ for _ in ()).throw(OSError("offline"))
    with open(update.STATE_FILE, "w", encoding="utf-8") as handle:
        json.dump({"checked": 0}, handle)
    update._found = ""
    update._check()
    check("offline is silent", update._found == "")
    update.latest = lambda timeout=0: asked.append(1) or "99.0.0"
    with open(update.STATE_FILE, "w", encoding="utf-8") as handle:
        json.dump({"checked": "yesterday", "latest": "0.1"}, handle)
    update._found = ""
    asked.clear()
    try:
        update._check()
        raised = ""
    except Exception as error:   # in the thread, a traceback on every start-up
        raised = repr(error)
    check("a time that will not read is 'never', not a crash",
          not raised and asked == [1] and update._found == "99.0.0", raised)
    with open(update.STATE_FILE, encoding="utf-8") as handle:
        check("and the file is written over with one that does",
              isinstance(json.load(handle)["checked"], float))
    update.latest = lambda timeout=0: (_ for _ in ()).throw(OSError("offline"))
    config.UPDATE_CHECK = False
    started = []
    real_thread = update.threading.Thread
    update.threading.Thread = lambda **k: started.append(k) or real_thread(target=lambda: 0)
    update.start_check()
    update.threading.Thread = real_thread
    config.UPDATE_CHECK = True
    check("UPDATE_CHECK off starts nothing", started == [])
finally:
    update.latest = real_latest

print("\n--- how this copy is upgraded ---")
kind, command = update.how_installed()
here = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if os.path.exists(os.path.join(here, ".git")):
    check("a git checkout is pulled, never pip-installed over",
          kind == "git" and command[:2] == ["git", "-C"] and command[-1] == "pull")
else:
    check("an installed copy is upgraded by the interpreter running it",
          kind in ("pip", "pipx", "uv"), kind)

installed = tempfile.mkdtemp(prefix="update-site-")
package = os.path.join(installed, "lib", "site-packages", "aetheris")
os.makedirs(package)
uv_env = tempfile.mkdtemp(prefix="update-uv-")
with open(os.path.join(uv_env, "uv-receipt.toml"), "w", encoding="utf-8") as handle:
    handle.write('[tool]\nrequirements = [{ name = "aetheris" }]\n')
check("a uv tool environment is upgraded with uv - it has no pip in it",
      update.how_installed(package, uv_env) == ("uv", ["uv", "tool", "upgrade", "aetheris"]),
      str(update.how_installed(package, uv_env)))
pipx_env = os.path.join(installed, "pipx", "venvs", "aetheris")
os.makedirs(pipx_env)
check("a pipx environment with pipx",
      update.how_installed(package, pipx_env)[0] == "pipx")
check("anything else with the pip of the interpreter running it",
      update.how_installed(package, installed)[1][:3] == [sys.executable, "-m", "pip"])

print("\n--- /update ---")
ran = []
real_run, real_latest, real_how = subprocess.run, update.latest, update.how_installed
update.latest = lambda timeout=update.CHECK_TIMEOUT: "99.0.0"
update.how_installed = lambda: ("pip", [sys.executable, "-m", "pip", "install",
                                        "--upgrade", "aetheris"])


class Finished:
    def __init__(self, code, err=""):
        self.returncode, self.stdout, self.stderr = code, "", err


try:
    where = []
    subprocess.run = lambda command, **k: ran.append(command) or where.append(k.get("cwd")) or Finished(0)
    said = said_by(update.run, lambda question: "n")
    check("it shows the command and asks first; no is no",
          ran == [] and "pip install --upgrade aetheris" in said and "Left as it is" in said,
          said)
    said = said_by(update.run, lambda question: "y")
    check("yes runs it", len(ran) == 1 and ran[0][-1] == "aetheris")
    check("from the harness's home, where no project's pip.py can stand in for pip",
          where == [paths.home()], str(where))
    check("and says it takes effect on the next start",
          "Installed 99.0.0" in said and "next time" in said and "/restart" in said, said)
    subprocess.run = lambda command, **k: Finished(1, "ERROR: no permission\n")
    said = said_by(update.run, lambda question: "y")
    check("a failure is reported with what it said", "failed (exit 1)" in said
          and "no permission" in said, said)
    update.how_installed = lambda: ("git", ["git", "-C", "/src", "pull"])
    ran.clear()
    subprocess.run = lambda command, **k: ran.append(command) or Finished(0)
    said = said_by(update.run, lambda question: "y")
    check("a git checkout is told to pull, and nothing is run",
          ran == [] and "git -C /src pull" in said, said)
    update.latest = lambda timeout=update.CHECK_TIMEOUT: __version__
    said = said_by(update.run, lambda question: "y")
    check("already the newest says so", "is the newest" in said, said)
finally:
    subprocess.run, update.latest, update.how_installed = real_run, real_latest, real_how


print("\n--- /update on Windows: the running launcher ---")
scripts = tempfile.mkdtemp(prefix="update-scripts-")
launcher = os.path.join(scripts, "aetheris.exe")


def write(path, text):
    with open(path, "w", encoding="utf-8") as handle:
        handle.write(text)


def read(path):
    with open(path, encoding="utf-8") as handle:
        return handle.read()


def pip_that(code, writes=True):
    """Stands in for pip: what it saw in Scripts, and the new launcher it writes."""
    def run(command, **k):
        ran.append(os.path.exists(launcher))
        if writes:
            write(launcher, "new")
        return Finished(code, "" if code == 0 else "ERROR: no network\n")
    return run


real_run, real_latest, real_how = subprocess.run, update.latest, update.how_installed
real_replace = os.replace
update.latest = lambda timeout=update.CHECK_TIMEOUT: "99.0.0"
update.how_installed = lambda: ("pip", [sys.executable, "-m", "pip", "install",
                                        "--upgrade", "aetheris"])
try:
    write(launcher, "old")
    ran = []
    subprocess.run = pip_that(0)
    said = said_by(update.run, lambda question: "y", True, scripts)
    aside = [n for n in os.listdir(scripts) if n.endswith(update.OLD_SUFFIX)]
    check("the launcher is out of pip's way while it runs", ran == [False], str(ran))
    check("pip's new launcher is the one left in place, the old kept aside",
          read(launcher) == "new" and len(aside) == 1 and "Installed 99.0.0" in said,
          f"{os.listdir(scripts)} {said}")
    update.sweep_old_launchers(scripts)
    check("a later start sweeps the old one",
          os.listdir(scripts) == ["aetheris.exe"], str(os.listdir(scripts)))

    write(launcher, "old")
    ran = []
    subprocess.run = pip_that(1, writes=False)
    said = said_by(update.run, lambda question: "y", True, scripts)
    check("a failed pip puts the launcher back",
          os.listdir(scripts) == ["aetheris.exe"] and read(launcher) == "old"
          and "failed (exit 1)" in said, f"{os.listdir(scripts)} {said}")

    ran = []
    subprocess.run = pip_that(0)

    tries = []

    def locked(src, dst):
        tries.append(src)
        raise PermissionError(32, "in use by another process")

    def answers(*given):
        given = list(given)
        return lambda question: given.pop(0)

    popened = []

    class Started:
        def __init__(self, args, **k):
            popened.append(dict(k, args=args))

    real_popen, real_pause = subprocess.Popen, update.RENAME_PAUSE
    subprocess.Popen, update.RENAME_PAUSE = Started, 0
    os.replace = locked
    try:
        said = said_by(update.run, answers("y", "y"), True, scripts)
        check("a launcher that will not move is tried again before giving up",
              len(tries) == update.RENAME_TRIES, str(tries))
        check("then the upgrade is offered for after exit, and the helper started",
              ran == [] and read(launcher) == "old" and len(popened) == 1
              and popened[0]["args"][:3] == [sys.executable, "-I", "-c"]
              and popened[0]["args"][3] == update.AFTER_EXIT
              and popened[0]["args"][4:6] == [str(os.getpid()), scripts]
              and json.loads(popened[0]["args"][6])[-1] == "aetheris"
              and "new window" in said, said)
        check("the helper runs from the home, in a window of its own",
              popened[0]["cwd"] == paths.home()
              and popened[0]["creationflags"] == getattr(subprocess, "CREATE_NEW_CONSOLE", 0),
              str(popened[0]))
        said = said_by(update.run, answers("y", "n"), True, scripts)
        check("declined: nothing started, the command to run by hand is shown",
              len(popened) == 1 and "Quit Aetheris" in said
              and "pip install --upgrade aetheris" in said, said)

        def refuses(args, **k):
            raise OSError("no console")
        subprocess.Popen = refuses
        said = said_by(update.run, answers("y", "y"), True, scripts)
        check("a helper that will not start: said so, with the command to run by hand",
              "no console" in said and "pip install --upgrade aetheris" in said, said)
    finally:
        os.replace = real_replace
        subprocess.Popen, update.RENAME_PAUSE = real_popen, real_pause

    ran = []
    subprocess.run = pip_that(0)
    write(launcher, "old")
    said_by(update.run, lambda question: "y", False, scripts)
    check("elsewhere nothing is moved", ran == [True]
          and not [n for n in os.listdir(scripts) if n.endswith(update.OLD_SUFFIX)])
finally:
    os.replace = real_replace
    subprocess.run, update.latest, update.how_installed = real_run, real_latest, real_how

print("\n--- /update on Windows: after exit ---")


def run_helper(pid, folder, command):
    """The helper as `/update` starts it, run here for real and answered."""
    return subprocess.run([sys.executable, "-I", "-c", update.AFTER_EXIT, str(pid), folder,
                           json.dumps(command)], input="\n", capture_output=True,
                          text=True, timeout=60)


def set_aside(folder):
    return [n for n in os.listdir(folder) if n.endswith(update.OLD_SUFFIX)]


dead = subprocess.Popen([sys.executable, "-c", "pass"])
dead.wait()
folder = tempfile.mkdtemp(prefix="update after exit ")     # a space, as Windows paths have
held = os.path.join(folder, "aetheris.exe")
write(held, "old")
done = run_helper(dead.pid, folder, [sys.executable, "-c", f"open({held!r}, 'w').write('new')"])
check("after exit: pip runs with the launcher out of the way and leaves the new one",
      done.returncode == 0 and read(held) == "new" and len(set_aside(folder)) == 1,
      f"{done.returncode} {os.listdir(folder)} {done.stdout} {done.stderr}")
for name in set_aside(folder):
    os.remove(os.path.join(folder, name))
write(held, "old")
done = run_helper(dead.pid, folder, [sys.executable, "-c", "import sys; sys.exit(3)"])
check("after exit: a failed pip puts the launcher back and names the retry command",
      done.returncode == 1 and read(held) == "old" and not set_aside(folder)
      and "sys.exit(3)" in done.stdout, f"{done.returncode} {done.stdout} {done.stderr}")
# Reaped the moment it ends: a child of ours left unreaped would still look
# alive to the helper, as a zombie.
waiting = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(2)"])
threading.Thread(target=waiting.wait, daemon=True).start()
began = time.time()
done = run_helper(waiting.pid, folder, [sys.executable, "-c", "pass"])
check("it waits for the session to end before it touches anything",
      time.time() - began >= 1.5 and done.returncode == 0, f"{time.time() - began:.1f}s")
for name in os.listdir(folder):
    os.remove(os.path.join(folder, name))
done = run_helper(dead.pid, folder, [sys.executable, "-c", "pass"])
check("no launcher to move: pip just runs", done.returncode == 0, done.stdout + done.stderr)

print()
if failures:
    print(f"{len(failures)} FAILURE(S): {failures}")
    sys.exit(1)
print("update checks passed")
