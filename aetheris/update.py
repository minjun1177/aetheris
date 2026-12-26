"""Whether a newer Aetheris is out, and `/update` to install it.

Nothing is installed without being asked. Upgrading the program that is
running changes it under the session - a Windows launcher in use cannot even
be replaced - and an upgrade is a change to somebody's machine, which is theirs
to agree to. So the check only tells, once a day at most and once a session,
and `/update` shows the command it is about to run and asks first.

How it upgrades depends on how it was installed, and getting that wrong is
worse than doing nothing: `pip install --upgrade` into a git checkout's
interpreter installs a second copy beside the one being edited, and inside a
pipx environment there may be no pip at all.
"""
import glob
import json
import os
import re
import site
import subprocess
import sys
import sysconfig
import threading
import time

from aetheris import __version__
from aetheris import atomic, config, paths
from aetheris.config import S

PACKAGE = "aetheris"
INDEX_URL = f"https://pypi.org/pypi/{PACKAGE}/json"
CHANGELOG_URL = "https://raw.githubusercontent.com/minjun1177/aetheris/main/CHANGELOG.md"
CHANGELOG_PAGE = "https://github.com/minjun1177/aetheris/blob/main/CHANGELOG.md"
CHECK_EVERY = 24 * 3600         # seconds between checks at start-up
CHECK_TIMEOUT = 5
STATE_FILE = paths.state("update.json")

_found = ""                     # a newer version the background check saw
_announced = False


def _version(text: str) -> tuple:
    """`1.10.0` as ((1, 10, 0), 1) - compared as numbers, not as text.

    Trailing zeros are dropped, so `1.1` and `1.1.0` are the same release. A
    suffix (`2.0.0rc1`) keeps its number and marks a pre-release, which comes
    before the release itself: whoever runs 2.0.0rc1 is told about 2.0.0. A
    `.post1` comes after it.
    """
    parts, stage = [], 1        # 0 before the release, 1 the release, 2 after
    for piece in str(text).strip().split("."):
        digits = ""
        for char in piece:
            if not char.isdecimal():
                break
            digits += char
        if digits:
            parts.append(int(digits))
        if digits != piece:     # a suffix: what follows it is its own number
            stage = 2 if piece[len(digits):].lower().startswith("post") else 0
            break
    while parts and parts[-1] == 0:
        parts.pop()
    return tuple(parts), stage


def newer(candidate: str, than: str = __version__) -> bool:
    return bool(candidate) and _version(candidate) > _version(than)


def latest(timeout: float = CHECK_TIMEOUT) -> str:
    """The newest version on PyPI. Raises when it cannot be found out."""
    import requests
    response = requests.get(INDEX_URL, timeout=timeout)
    response.raise_for_status()
    return str(response.json()["info"]["version"])


def how_installed(package_dir: str = "", prefix: str = "") -> tuple:
    """(kind, command): how this copy is upgraded.

    "git" for a checkout - the command is a suggestion, never run: pulling is a
    decision about a working tree. "uv", "pipx" and "pip" are run by `/update`.
    `package_dir` and `prefix` default to this copy's own.

    A `uv tool install` environment has no pip in it, so `python -m pip` there
    fails; uv leaves `uv-receipt.toml` at the root of every tool environment,
    wherever `UV_TOOL_DIR` put it, and that is what is looked for.
    """
    package_dir = package_dir or os.path.dirname(os.path.abspath(__file__))
    root = os.path.dirname(package_dir)
    if os.path.exists(os.path.join(root, ".git")):
        return "git", ["git", "-C", root, "pull"]
    prefix = prefix or sys.prefix
    if os.path.exists(os.path.join(prefix, "uv-receipt.toml")):
        return "uv", ["uv", "tool", "upgrade", PACKAGE]
    folded = os.path.normcase(prefix)
    if "pipx" in folded and "venvs" in folded:
        return "pipx", ["pipx", "upgrade", PACKAGE]
    return "pip", [sys.executable, "-m", "pip", "install", "--upgrade", PACKAGE]


# ---------------------------------------------------------------------------
# the Windows launcher
# ---------------------------------------------------------------------------
# On Windows `aetheris.exe` in Scripts is the process running this session, and
# a running .exe cannot be overwritten or deleted - pip stops with WinError 32.
# It can be renamed, though, within its own folder. So before pip runs, the
# launcher is moved aside; pip then finds nothing to remove and writes the new
# one. The renamed file is still in use until this session ends, so it is
# swept on a later start.

OLD_SUFFIX = ".old"


def _scripts_dir(package_dir: str = "") -> str:
    """Where pip keeps this copy's launcher: the user scheme's Scripts for a
    `--user` install, the interpreter's own otherwise."""
    package_dir = os.path.normcase(os.path.abspath(
        package_dir or os.path.dirname(os.path.abspath(__file__))))
    try:
        user_site = os.path.normcase(os.path.abspath(site.getusersitepackages()))
    except Exception:
        user_site = ""
    if user_site and package_dir.startswith(user_site + os.sep):
        return sysconfig.get_path("scripts", f"{os.name}_user")
    return sysconfig.get_path("scripts")


def _launchers(scripts_dir: str) -> list:
    path = os.path.join(scripts_dir, f"{PACKAGE}.exe")
    return [path] if os.path.isfile(path) else []


def move_launchers_aside(scripts_dir: str) -> list:
    """Rename each launcher out of pip's way. Returns [(moved_to, original)].

    Raises OSError when one will not move; any already moved are put back
    first, so a failure leaves Scripts as it was.
    """
    moved = []
    for path in _launchers(scripts_dir):
        aside = f"{path}.{os.getpid()}{OLD_SUFFIX}"
        try:
            os.replace(path, aside)
        except OSError:
            put_back(moved)
            raise
        moved.append((aside, path))
    return moved


def put_back(moved: list) -> None:
    """Undo `move_launchers_aside` where pip did not write a new launcher."""
    for aside, path in moved:
        if not os.path.exists(path):
            try:
                os.replace(aside, path)
            except OSError:
                pass


def sweep_old_launchers(scripts_dir: str = "") -> None:
    """Delete launchers an earlier `/update` moved aside. One still in use -
    another session running the old version - stays until a later start."""
    if os.name != "nt" and not scripts_dir:
        return
    pattern = os.path.join(glob.escape(scripts_dir or _scripts_dir()),
                           f"{PACKAGE}.exe.*{OLD_SUFFIX}")
    for path in glob.glob(pattern):
        try:
            os.remove(path)
        except OSError:
            pass


# When even the rename is refused - the launcher, or a scanner, holds the file
# open - nothing can be done while this session runs. So the upgrade is left
# to a helper that outlives it: the interpreter itself (never the launcher, so
# it holds nothing in Scripts), started in a window of its own, which waits for
# this process to end, moves the launcher aside as `/update` would have, and
# runs pip. Self-contained: it must not import aetheris, which pip replaces.
# Run as `python -I -c AFTER_EXIT <pid> <scripts dir> <command as JSON>`.
AFTER_EXIT_WAIT = 30        # seconds it keeps trying to move the launcher

AFTER_EXIT = r'''
import json, os, subprocess, sys, time

pid, scripts, command = int(sys.argv[1]), sys.argv[2], json.loads(sys.argv[3])
shown = subprocess.list2cmdline(command)


def pause():
    try:
        input("Press Enter to close this window.")
    except EOFError:
        pass


def wait_for(pid):
    if os.name == "nt":
        import ctypes
        kernel = ctypes.windll.kernel32
        handle = kernel.OpenProcess(0x00100000, False, pid)     # SYNCHRONIZE
        if handle:                                               # else: already gone
            kernel.WaitForSingleObject(handle, 0xFFFFFFFF)
            kernel.CloseHandle(handle)
        return
    while True:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return
        except PermissionError:
            pass
        time.sleep(0.2)


print("Waiting for Aetheris to close...", flush=True)
wait_for(pid)
launcher = os.path.join(scripts, "PACKAGE.exe")
aside = f"{launcher}.{os.getpid()}.old"
moved = False
if os.path.exists(launcher):
    deadline = time.time() + WAIT
    while not moved:
        try:
            os.replace(launcher, aside)
            moved = True
        except OSError as error:
            if time.time() >= deadline:
                print(f"PACKAGE.exe is still in use ({error}) - another Aetheris may "
                      f"still be running. Close it, then run:\n  {shown}")
                pause()
                sys.exit(1)
            time.sleep(0.5)
print(f"Running: {shown}", flush=True)
code = subprocess.call(command)
if code:
    if moved and not os.path.exists(launcher):
        try:
            os.replace(aside, launcher)
        except OSError:
            pass
    print(f"The update failed (exit {code}). To try again, run:\n  {shown}")
    pause()
    sys.exit(1)
print("Aetheris updated.")
pause()
'''.replace("PACKAGE", PACKAGE).replace("WAIT", str(AFTER_EXIT_WAIT))

RENAME_TRIES = 3            # the rename is tried this often before giving up on it
RENAME_PAUSE = 0.5          # seconds between tries


def start_after_exit(command: list, scripts_dir: str) -> None:
    """Start the helper that runs `command` once this session has ended.
    Raises OSError when it cannot be started."""
    subprocess.Popen(
        [sys.executable, "-I", "-c", AFTER_EXIT, str(os.getpid()), scripts_dir,
         json.dumps(command)],
        cwd=paths.ensure_home(), close_fds=True,
        creationflags=getattr(subprocess, "CREATE_NEW_CONSOLE", 0))


# ---------------------------------------------------------------------------
# the check at start-up
# ---------------------------------------------------------------------------

def _read_state() -> dict:
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as handle:
            data = json.load(handle)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _checked(state: dict) -> float:
    """When the last check ran. Anything that is not a time is "never": the
    file is ours, but a hand or an older version may have written it, and a
    value that will not read must not stop every later check."""
    try:
        return float(state.get("checked") or 0)
    except (TypeError, ValueError):
        return 0.0


def _check() -> None:
    global _found
    state = _read_state()
    seen = str(state.get("latest") or "")
    if time.time() - _checked(state) >= CHECK_EVERY:
        try:
            seen = latest()
        except Exception:
            return              # offline, or PyPI is down: say nothing
        try:
            paths.ensure_home()
            atomic.write_json(STATE_FILE, {"checked": time.time(), "latest": seen})
        except Exception:
            pass
    if newer(seen):
        _found = seen


def start_check() -> None:
    """Look in the background. Nothing waits on it; `announce` reads it."""
    sweep_old_launchers()
    if not config.UPDATE_CHECK:
        return
    threading.Thread(target=_check, name="update-check", daemon=True).start()


def announce() -> None:
    """Say once, between turns, that a newer version is out."""
    global _announced
    if _found and not _announced:
        _announced = True
        print(f"  {S.INFO}↑ Aetheris {_found} is out (this is {__version__}) - "
              f"/update installs it.{S.R}\n")


# ---------------------------------------------------------------------------
# /update
# ---------------------------------------------------------------------------

def run(ask, windows: bool = os.name == "nt", scripts_dir: str = "") -> None:
    """`/update`: find the newest version, and install it if asked to.

    `ask` puts a question to whoever is driving and returns the answer.
    `windows` and `scripts_dir` stand in for this machine's in tests.
    """
    print(f"  {S.GRAY}Asking PyPI for the newest {PACKAGE}...{S.R}")
    try:
        found = latest()
    except Exception as error:
        print(f"  {S.ERR}✗ Could not find out: {error}{S.R}\n")
        return
    if not newer(found):
        print(f"  {S.OK}✓ {__version__} is the newest.{S.R}\n")
        return
    kind, command = how_installed()
    print(f"  {S.INFO}↑ {found} is out; this is {__version__}.{S.R}")
    if kind == "git":
        print(f"  {S.GRAY}This copy runs from a git checkout, so it is updated "
              f"there:{S.R} {S.WHITE}{' '.join(command)}{S.R}\n")
        return
    print(f"  {S.GRAY}It would run:{S.R} {S.WHITE}{' '.join(command)}{S.R}")
    answer = (ask(f"  {S.INFO}Install it now? (y/N) ›{S.R} ") or "").strip().lower()
    if answer not in ("y", "yes"):
        print(f"  {S.GRAY}Left as it is.{S.R}\n")
        return
    moved = []
    if windows and kind == "pip":
        scripts_dir = scripts_dir or _scripts_dir()
        for attempt in range(RENAME_TRIES):
            try:
                moved = move_launchers_aside(scripts_dir)
                break
            except OSError as error:
                refused = error
                if attempt + 1 < RENAME_TRIES:
                    time.sleep(RENAME_PAUSE)      # a scanner may let go of it
        else:
            print(f"  {S.ERR}✗ Windows will not let the running {PACKAGE}.exe be "
                  f"moved aside ({refused}), so pip cannot replace it now.{S.R}")
            later = (ask(f"  {S.INFO}Update when Aetheris exits? (Y/n) ›{S.R} ")
                     or "").strip().lower()
            if later in ("", "y", "yes"):
                try:
                    start_after_exit(command, scripts_dir)
                    print(f"  {S.OK}✓ Quit Aetheris - the update runs in a new window."
                          f"{S.R}\n")
                    return
                except OSError as error:
                    print(f"  {S.ERR}✗ Could not start the update window: {error}{S.R}")
            print(f"  {S.GRAY}Quit Aetheris and run it from a new terminal:{S.R} "
                  f"{S.WHITE}{' '.join(command)}{S.R}\n")
            return
    try:
        # Not in the project: `python -m pip` puts the working directory first
        # on `sys.path`, so a cloned repository's `pip.py` would run instead.
        finished = subprocess.run(command, capture_output=True, text=True, errors="replace",
                                  timeout=600, cwd=paths.ensure_home())
    except (OSError, subprocess.TimeoutExpired) as error:
        put_back(moved)
        print(f"  {S.ERR}✗ It did not run: {error}{S.R}\n")
        return
    if finished.returncode != 0:
        put_back(moved)
        tail = (finished.stderr or finished.stdout or "").strip().splitlines()[-6:]
        print(f"  {S.ERR}✗ It failed (exit {finished.returncode}):{S.R}")
        for line in tail:
            print(f"    {S.GRAY}{line}{S.R}")
        print()
        return
    print(f"  {S.OK}✓ Installed {found}. It takes effect the next time Aetheris "
          f"starts - this session goes on as {__version__}. /restart does that now.{S.R}\n")


# ---------------------------------------------------------------------------
# /changelog
# ---------------------------------------------------------------------------

def since(text: str, version: str = __version__) -> str:
    """A changelog from its newest entry down to `version`'s own."""
    kept = []
    text = re.sub(r"(?m)^---\n+", "", text)          # the rule between two versions
    for section in re.split(r"(?m)^(?=## )", text)[1:]:
        name = (section[3:].split() or [""])[0]
        if not re.match(r"Unreleased$|\d", name):
            continue                    # a page about the changelog, not a version
        if name != "Unreleased" and newer(version, name):
            # Older than this one. Shown only when nothing else is there to be.
            return "".join(kept) or section
        kept.append(section)
    return "".join(kept)


def changelog() -> None:
    """`/changelog`: what is new up to here, and what an update would bring.

    An installed copy does not carry the file, and one it carried could not
    tell what came after it, so it is read from GitHub.
    """
    from aetheris import renderer
    try:
        if how_installed()[0] == "git":
            root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
            with open(os.path.join(root, "CHANGELOG.md"), encoding="utf-8") as handle:
                text = handle.read()
        else:
            import requests
            response = requests.get(CHANGELOG_URL, timeout=CHECK_TIMEOUT)
            response.raise_for_status()
            text = response.content.decode("utf-8")
        text = since(text).rstrip()
        if not text:
            raise ValueError("what came back is not one")       # a sign-in page, say
    except Exception as error:
        print(f"  {S.ERR}✗ Could not read the changelog: {error}{S.R}")
        print(f"  {S.GRAY}It is at {CHANGELOG_PAGE}{S.R}\n")
        return
    print(f"\n  {S.BOLD}{S.ACCENT}Changelog{S.R}  "
          f"{S.MUTED}(newest first; this is {__version__}){S.R}")
    print(f"  {config._hr(width=44)}")
    # An entry's own line breaks go, since they cut `code` in two; it is wrapped
    # again for this window.
    whole = re.sub(r"\n  (?=\S)", " ", text)
    for line in renderer._render_full(whole).split("\n"):
        print("\n    ".join(config.wrap_cells(line, max(20, config.tw() - 6), by_word=True)))
    print()
