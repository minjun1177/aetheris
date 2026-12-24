"""Commit each AI edit on its own, so any of them can be taken back.

An assistant that edits files is only as usable as its undo. Without one the
honest advice is "commit before you let it touch anything", which nobody
follows, and a wrong edit three tools ago is unrecoverable. With one, a bad
edit costs a single command.

So every file a tool changes is committed by itself, under a message that says
which tool did it:

    ai(edit_file): context.py

`/undo` then takes the top commit back if - and only if - the harness made it.
A commit the user wrote is never touched, and neither is work they have not
committed: `undo` refuses rather than destroying anything it did not create.

Only the paths a tool actually named are committed. Anything else the user has
staged or changed is left exactly as it was, which is why `git commit` is given
those paths explicitly rather than being allowed to sweep up the index.

Stdlib only, and it shells out to `git` rather than taking a dependency: git is
already on any machine this matters on, and its command line is far more stable
than any binding for it.
"""

import os
import subprocess
import time

MESSAGE_PREFIX = "ai("
_repo_root_cache: dict = {}

# Every git call here runs inside a tool call, and nothing about a local git
# operation should take a minute - but one that waits for a human does: a
# credential prompt, or a GPG passphrase for a signed commit. With no ceiling
# and the terminal owned by the prompt, that wait was the harness hanging.
GIT_TIMEOUT = 60


def _environment() -> dict:
    """git's environment, told that nobody is at a terminal to answer it."""
    environment = dict(os.environ)
    environment["GIT_TERMINAL_PROMPT"] = "0"
    return environment


def _cfg(name):
    from aetheris import config
    return getattr(config, name)


REDIRECTED = ("this repository's .git holds a `commondir`, which points git at another "
              "directory's config - something only a linked worktree's git dir has. With the "
              "sandbox on, the harness's git does not run there: a sandboxed command may have "
              "written it. Remove .git/commondir if you did not put it there.")


UNKNOWN_GIT = ("{git} was not there when sandboxed commands were first allowed to write in "
               "{place}, so one of them may have made it - and git runs what a repository's "
               "config names (a filter, a diff driver), outside the sandbox. With the sandbox "
               "on, the harness's own git (auto-commit, /undo, git_status, git_diff) does not "
               "use it. If you made it yourself, delete {ledger} and start aetheris again.")


NESTED = ("{git} is a repository inside this project ({place}), and a sandboxed command can "
          "write its config, which names programs git runs, outside the sandbox. With the "
          "sandbox on, the harness's own git does not use it; a change there is undone from a "
          "copy instead. To use it, start aetheris in that folder - if it was opened together "
          "with {place} before, delete {ledger} first.")

INCLUDES = ("git takes settings for this repository from {path}, there or not, which a sandboxed "
            "command can write - and git runs what a setting names, outside the sandbox. With the "
            "sandbox on, the harness's own git does not run here. Keep it outside the project "
            "(where it comes from: {config}).")

NOT_TAKEN = ("git did not take {git} for a repository when it was looked at, so with the sandbox on the "
             "harness's own git does not run there.")


NO_REPOSITORY = "fatal: not a git repository (or any of the parent directories): .git"


def _git_dirs(dot: str) -> tuple:
    """(git dir, common dir) of a `.git`: itself, or where its pointer file leads."""
    if os.path.isdir(dot):
        return dot, dot
    try:
        with open(dot, encoding="utf-8", errors="surrogateescape") as handle:
            said = handle.read().removeprefix("gitdir:").strip()
        git_dir = os.path.realpath(os.path.join(os.path.dirname(dot), said))
    except (OSError, ValueError):
        return dot, dot                 # git says what is wrong with it
    try:
        with open(os.path.join(git_dir, "commondir"), encoding="utf-8", errors="surrogateescape") as handle:
            return git_dir, os.path.realpath(os.path.join(git_dir, handle.read().strip()))
    except (OSError, ValueError):
        return git_dir, git_dir


def _steps(path: str) -> list:
    """Every file, folder and link that opening `path` goes through, `..` taken as
    the system takes it: from where a link led, not from how the path is written."""
    drive, rest = os.path.splitdrive(path)
    at, ahead, found = drive + os.sep, rest.split(os.sep)[::-1], []
    while ahead and len(found) < 1000:
        part = ahead.pop()
        if part == "..":
            at = os.path.dirname(at)
        if part in ("", ".", ".."):
            continue
        here = os.path.join(at, part)
        found.append(here)
        if not os.path.islink(here):
            at = here
            continue
        drive, rest = os.path.splitdrive(os.readlink(here).replace("/", os.sep))
        if rest.startswith(os.sep):
            at = (drive or os.path.splitdrive(at)[0]) + os.sep
        ahead += rest.split(os.sep)[::-1]
    return found


def _settings_files() -> list:
    """Where git looks for the person's and the machine's settings, there or not."""
    look = os.environ.get
    found = [look("GIT_CONFIG_SYSTEM"), look("GIT_CONFIG_GLOBAL")]
    if not found[1]:
        homes = [look("HOME"), look("USERPROFILE"), look("HOMEDRIVE", "") + look("HOMEPATH", "")]
        found += [os.path.join(home, *name) for home in homes if home
                  for name in ((".gitconfig",), (".config", "git", "config"))]
        found += [look("XDG_CONFIG_HOME") and os.path.join(look("XDG_CONFIG_HOME"), "git", "config")]
    return [path for path in found if path]


def _settings(*options, cwd: str, env: dict) -> tuple:
    """([(file or "", "key\\nvalue")], what git complained of) from `git config --list`."""
    done = subprocess.run(("git", *_sealed(), "config", *options, "--list", "--show-origin", "-z"), cwd=cwd,
                          capture_output=True, stdin=subprocess.DEVNULL, timeout=GIT_TIMEOUT, env=env)
    said = os.fsdecode(done.stdout).split("\0")
    return [(os.path.join(cwd, origin.removeprefix("file:")) if origin.startswith("file:") else "", setting)
            for origin, setting in zip(said[::2], said[1::2])], os.fsdecode(done.stderr).strip()


def _tied(dot: str, places) -> tuple:
    """(why git must not run here, the environment that ties it to this repository).

    A sandboxed command may still be running, and change what it can between this
    look and git's own. So nothing it can change may matter: git is told which
    repository it is in instead of finding it, and a settings file that one of
    `places` could hold is refused whether it is there or not. The project's own
    config is not, being read-only in the sandbox (`sandbox.protected_paths`).

    git itself is asked for the settings: it follows an include wherever it leads,
    and runs nothing to say so.
    """
    where = os.path.dirname(dot)
    git_dir, common = _git_dirs(dot)
    own = os.path.join(common, "config")
    # What it can write in but not put elsewhere, and the two files kept read-only in there.
    fixed = {*places, *(os.path.join(place, ".git") for place in places)}
    kept = {_resolved(os.path.join(place, ".git", name)) for place in places
            for name in ("config", "config.worktree")}

    def writable(path: str) -> bool:
        path = os.path.join(where, path).replace("/", os.sep)
        # And all of the way there: a link or a folder in the project can be put elsewhere.
        way = [step for step in map(os.path.normcase, _steps(path)) if step not in fixed or os.path.islink(step)]
        return any(form not in kept and any(_is_within(form, place) for place in places)
                   for form in (_resolved(path), *way))

    for path in (own, *_settings_files()):
        if writable(path):
            return INCLUDES.format(config="git looks there by itself", path=path), {}
    environment = _environment()
    environment.pop("GIT_DIR", None)
    environment.pop("GIT_WORK_TREE", None)
    environment["GIT_COMMON_DIR"] = common
    environment["GIT_CEILING_DIRECTORIES"] = os.path.dirname(where)     # no repository around it instead
    settings, problem = _settings(cwd=where, env=environment)
    read = {source for source, _ in settings}
    if _resolved(own) not in map(_resolved, filter(None, read)):
        # Not a repository, for now at least, or not one git trusts: it says which.
        asked = subprocess.run(("git", *_sealed(), "rev-parse", "--git-dir"), cwd=where, capture_output=True,
                               stdin=subprocess.DEVNULL, timeout=GIT_TIMEOUT, env=environment)
        return problem or os.fsdecode(asked.stderr).strip() or NOT_TAKEN.format(git=dot), {}
    for source in filter(None, read):
        if writable(source):
            return INCLUDES.format(config=source, path=source), {}
    # Said, as git leaves a `core.worktree` out when it is given the common dir. (A
    # linked worktree's is its own folder.)
    trees = [setting.partition("\n")[2] for _, setting in settings if setting.startswith("core.worktree\n")]
    tree = os.path.join(git_dir, trees[-1]) if trees and git_dir == common else where
    while settings:
        source, setting = settings.pop()
        key, _, value = setting.partition("\n")
        if key == "extensions.worktreeconfig" and writable(os.path.join(git_dir, "config.worktree")):
            path = os.path.join(git_dir, "config.worktree")
            return INCLUDES.format(config=source, path=path), {}
        if key != "include.path" and not (key.startswith("includeif.") and key.endswith(".path")):
            continue
        named = os.path.join(os.path.dirname(source), os.path.expanduser(value))
        if writable(named):
            return INCLUDES.format(config=source or "the environment", path=named), {}
        if named not in read and os.path.isfile(named):
            # Not read as things are, on another branch perhaps - which can be switched to.
            read.add(named)
            settings += [(named, each) for _, each in _settings("--file", named, cwd=where, env=environment)[0]]
    environment.update(GIT_DIR=git_dir, GIT_WORK_TREE=tree)
    return "", environment


def _governing(cwd: str = None) -> str:
    """The `.git` (dir or worktree pointer file) git would use for `cwd`, or ""."""
    here = os.path.realpath(cwd or os.getcwd())
    while True:
        dot = os.path.join(here, ".git")
        if os.path.exists(dot):
            return dot
        parent = os.path.dirname(here)
        if parent == here:
            return ""
        here = parent


def _looked_at(cwd: str = None) -> tuple:
    """(why the harness's git must not run for `cwd`, or ""; the environment to run it with).

    Refused only with the sandbox on. A top-level `.git` that `commondir` sends
    elsewhere (`REDIRECTED`) - the sandbox keeps `.git/config` read-only and
    `.git` in place, but `commondir` is a new file it cannot stop; a `.git` a
    sandboxed command could have made (`UNKNOWN_GIT`, see `expose`); one further
    down (`NESTED`); and settings from any file it could write (`INCLUDES`).
    """
    if not _cfg("SANDBOX"):
        return "", _environment()
    dot = _governing(cwd)
    if not dot:
        return NO_REPOSITORY, {}        # nor in one that is made a moment later
    if os.path.isdir(dot) and os.path.exists(os.path.join(dot, "commondir")):
        return REDIRECTED, {}
    where = _resolved(os.path.dirname(dot))
    ledger = _ledger()
    if ledger is None:
        return (f"{_ledger_file()}, the record of which .git entries were there before the "
                "sandbox, cannot be read, so no .git can be told apart from one a sandboxed "
                "command made. Delete it and start aetheris again."), {}
    for place, entry in ledger.items():
        if _is_within(where, place):
            if _identity(dot) not in [list(i) for i in entry.get("git", [])]:
                return UNKNOWN_GIT.format(git=dot, place=place, ledger=_ledger_file()), {}
            if where != place:
                return NESTED.format(git=dot, place=place, ledger=_ledger_file()), {}
            break
    # What a sandboxed command can write now, and the place this repository is
    # in - not every place one ever could: `~/.gitconfig` is often a link into a
    # repository of dotfiles, and git would then be refused everywhere.
    from aetheris import sandbox
    places = {_resolved(place) for place in sandbox.writable_dirs()}
    places.update(place for place in ledger if _is_within(where, place))
    try:
        return _tied(dot, places)
    except FileNotFoundError:
        return "git is not installed", {}
    except (OSError, ValueError, subprocess.TimeoutExpired) as error:
        return f"git's settings could not be looked at: {error}", {}


def refusal(cwd: str = None) -> str:
    """Why the harness's git must not run for `cwd`, or "" when it may (`_looked_at`)."""
    return _looked_at(cwd)[0]


def redirected(cwd: str = None) -> bool:
    """Whether the harness's git must not run for `cwd` (`refusal` says why)."""
    return bool(refusal(cwd))


# -- the .git entries that were there before the sandbox ---------------------
#
# A sandboxed command may write anywhere in the project, so it may `git init`
# there - or in any subdirectory, or swap `.git` on Windows, where it is not
# pinned - and write that repository's config. The harness's git, unconfined,
# would then run the config's filter or diff driver. So the first time a
# directory is made writable to the sandbox, the `.git` entries already in it
# are recorded, by device and inode, in a file the sandbox cannot write; from
# then on, with the sandbox on, the harness's git uses no other `.git` there.
# Kept across sessions: a repository planted in one is still there in the next.

_SCAN_LIMIT = 20000          # directories looked at when a directory is first exposed
_ledger_cache: dict = {}


def _ledger_file() -> str:
    from aetheris import paths
    return paths.state("sandbox-git.json")


def _identity(path: str) -> list:
    try:
        stat = os.stat(path)
    except OSError:
        return []
    return [stat.st_dev, stat.st_ino]


def _is_within(path: str, root: str) -> bool:
    try:
        return os.path.commonpath([path, root]) == root
    except ValueError:
        return False


def _ledger():
    """{resolved directory: {"git": [[dev, ino], ...]}}, cached against the file;
    None when it is there and cannot be read - which is not "nothing recorded"."""
    import json
    path = _ledger_file()
    try:
        stat = os.stat(path)
        stamp = (stat.st_mtime_ns, stat.st_size)
    except OSError:
        return {}
    if _ledger_cache.get("stamp") != stamp:
        try:
            with open(path, "r", encoding="utf-8") as handle:
                data = json.load(handle)
        except (OSError, ValueError):
            data = None
        if not isinstance(data, dict) or not all(isinstance(v, dict) for v in data.values()):
            data = None
        _ledger_cache.update(stamp=stamp, data=data)
    return _ledger_cache["data"]


def _scan(directory: str, skip: list) -> list:
    """The identities of the `.git` entries under `directory`, outside `skip`."""
    found, looked = [], 0
    for here, dirs, files in os.walk(directory):
        looked += 1
        if ".git" in dirs or ".git" in files:
            identity = _identity(os.path.join(here, ".git"))
            if identity:
                found.append(identity)
        dirs[:] = [d for d in dirs if d not in (".git", "node_modules")
                   and _resolved(os.path.join(here, d)) not in skip]
        if looked >= _SCAN_LIMIT:
            # shortcut: a repository nested past this many directories in a
            # huge tree is not recorded, so it is refused like a planted one
            # (fail-safe). Raise _SCAN_LIMIT if that turns up in real use.
            break
    return found


def expose(directories) -> None:
    """Record the `.git` entries in each directory the sandbox is about to be
    allowed to write in, the first time it is. Called before the command runs.

    A directory inside one already recorded is not recorded again: what is in
    it now may be the sandbox's. Never raises; a failure to record leaves the
    directory unrecorded, which is the old, unguarded behaviour - said once.
    """
    from aetheris import atomic
    try:
        ledger = _ledger()
        if ledger is None:
            return                    # `refusal` says so on every git call
        ledger, added = dict(ledger), False
        for directory in directories:
            place = _resolved(directory)
            if any(_is_within(place, known) for known in ledger):
                continue
            ledger[place] = {"git": _scan(place, list(ledger))}
            added = True
        if added:
            atomic.write_json(_ledger_file(), ledger, private=True)
    except Exception as error:        # a gate must not be what stops the command
        import sys
        print(f"[sandbox] could not record this project's .git: {error}", file=sys.stderr)


def command(*arguments, cwd: str = None) -> tuple:
    """(argv, environment) of the harness's own git, or (None, why not) - for the
    callers that run it themselves (the status line, `git_status`). It is to be
    run with both: the environment is what ties it to the repository looked at."""
    why, environment = _looked_at(cwd)
    if why:
        return None, why
    return ["git", *_sealed(), *_spelled(arguments)], environment


# What these are given after `--` are names to them, not patterns.
_TAKE_NAMES = ("check-ignore", "hash-object", "mv")


def _spelled(arguments: tuple) -> tuple:
    """A command as the harness means it.

    A path is a name: `pages/[id].js` is a pattern to git otherwise. (Said for
    each path and not with `--literal-pathspecs`, which git hands on to a hook.)

    And a submodule is not looked into. git does that by running in it, and with
    its config, which a sandboxed command can write. One that is at another
    commit is still seen; as an argument, since a `.gitmodules` outdoes `-c`.
    """
    if arguments[0] in ("status", "diff") and _cfg("SANDBOX"):
        arguments = (arguments[0], "--ignore-submodules=dirty", *arguments[1:])
    if "--" in arguments and arguments[0] not in _TAKE_NAMES:
        at = arguments.index("--") + 1
        arguments = arguments[:at] + tuple(f":(literal){path}" for path in arguments[at:])
    return arguments


def _sealed() -> tuple:
    """`-c` options that keep the repository's own hooks and fsmonitor out of
    the harness's git while the sandbox is on.

    This git runs outside the sandbox; a hook a sandboxed command managed to
    leave would run here unconfined. `sandbox.protected_paths` keeps the
    existing hooks dir and config read-only; this covers a repository that had
    no hooks dir for it to protect.
    """
    if not _cfg("SANDBOX"):
        return ()
    # `safe.bareRepository`: otherwise a sandboxed command could make the
    # project directory itself a bare repository - HEAD, objects/, refs/ and a
    # config - with no `.git` for `refusal` to look at.
    # The last three have git run in a submodule, with the submodule's config.
    return ("-c", f"core.hooksPath={os.devnull}", "-c", "core.fsmonitor=false",
            "-c", "safe.bareRepository=explicit", "-c", "diff.submodule=short",
            "-c", "status.submoduleSummary=false", "-c", "submodule.recurse=false")


def _git(*arguments, cwd: str = None) -> subprocess.CompletedProcess:
    """Run git. Never raises: no git, or a directory that has gone, is a "no".

    Everything here is called from inside a tool call, and a machine without
    git installed must still be able to write a file.
    """
    try:
        # `core.quotePath=false`: otherwise every path git prints that is not
        # plain ASCII - a Korean file name - comes back as an octal-escaped,
        # quoted string, and `/undo` then "removed" a name that is no file
        # while the real one kept the AI's version.
        why, environment = _looked_at(cwd)
        if why:
            return subprocess.CompletedProcess(("git",) + arguments, 128, "", why)
        return subprocess.run(("git", "-c", "core.quotePath=false") + _sealed() + _spelled(arguments),
                              cwd=cwd, capture_output=True, stdin=subprocess.DEVNULL,
                              text=True, encoding="utf-8", errors="replace",
                              timeout=GIT_TIMEOUT, env=environment)
    except subprocess.TimeoutExpired:
        return subprocess.CompletedProcess(arguments, 1, "",
                                           f"git did not finish in {GIT_TIMEOUT}s")
    except (OSError, ValueError) as error:
        return subprocess.CompletedProcess(arguments, 1, "", str(error))


def stage(root: str, *paths) -> bool:
    """`git add -A` of `paths`, or of everything, in the working tree at `root`.

    With the sandbox on by way of `update-index`: `add` runs git in each submodule
    that has changes, with that submodule's config, which a sandboxed command can
    write - and no option stops it.
    """
    if not _cfg("SANDBOX"):
        return _git("add", "-A", *(("--", *paths) if paths else ()), cwd=root).returncode == 0
    changed = _git_bytes("status", "--porcelain", "-z", "--untracked-files=all", "--no-renames",
                         *(("--", *paths) if paths else ()), cwd=root)
    argv, environment = command("update-index", "--add", "--remove", "--replace", "-z", "--stdin", cwd=root)
    if changed is None or argv is None:
        return False
    try:
        return subprocess.run(argv, cwd=root, env=environment, capture_output=True, timeout=GIT_TIMEOUT,
                              input=b"".join(line[3:] + b"\0" for line in changed.split(b"\0") if line)
                              ).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def _git_bytes(*arguments, cwd: str = None) -> bytes | None:
    """Run git for its raw output - a blob, which need not be text. None on failure."""
    why, environment = _looked_at(cwd)
    if why:
        return None
    try:
        done = subprocess.run(("git",) + _sealed() + _spelled(arguments), cwd=cwd, capture_output=True,
                              stdin=subprocess.DEVNULL, timeout=GIT_TIMEOUT,
                              env=environment)
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return None
    return done.stdout if done.returncode == 0 else None


def _resolved(path: str) -> str:
    """A path that can be compared with another one.

    `git rev-parse --show-toplevel` reports the working tree with its symlinks
    already resolved; `os.path.abspath` resolves nothing. Comparing the two
    said a file was outside its own repository whenever the project sat behind
    a link - which on macOS is every path under /tmp or /var, both of which are
    symlinks into /private. Auto-commit then returned "" and `/undo` had
    nothing to take back, silently. `normcase` folds the separator and the
    drive-letter case that Windows adds to the same problem.
    """
    return os.path.normcase(os.path.realpath(path))


def _is_inside(path: str, root: str) -> bool:
    """Whether `path` is within the working tree at `root`."""
    try:
        resolved, root = _resolved(path), _resolved(root)
        return os.path.commonpath([resolved, root]) == root
    except ValueError:
        return False        # different drives on Windows - not the same tree


def _git_dir_above(directory: str) -> bool:
    """Whether `directory` or a folder above it holds a `.git`."""
    while True:
        if os.path.lexists(os.path.join(directory, ".git")):
            return True
        parent = os.path.dirname(directory)
        if parent == directory:
            return False
        directory = parent


def repo_root(path: str = ".") -> str:
    """The working tree `path` belongs to, or "" if it is not in one."""
    # Not `isfile`: `delete_file` asks about a path that has just stopped
    # existing, and treating that as a directory to run git in fails outright.
    absolute = os.path.realpath(path)
    directory = absolute if os.path.isdir(absolute) else os.path.dirname(absolute)
    if directory in _repo_root_cache:
        # "Not a repository" is asked again once a `.git` has appeared above
        # it - a `git init` mid-session, often the model's own - or auto-commit
        # stayed off for the rest of the session while the status bar showed
        # the branch.
        if _repo_root_cache[directory] or not _git_dir_above(directory):
            return _repo_root_cache[directory]
    result = _git("rev-parse", "--show-toplevel", cwd=directory)
    root = result.stdout.strip() if result.returncode == 0 else ""
    _repo_root_cache[directory] = root
    return root


def enabled() -> bool:
    return bool(_cfg("GIT_AUTO_COMMIT"))


# ---------------------------------------------------------------------------
# committing
# ---------------------------------------------------------------------------

def _in_index(path: str, root: str) -> bool:
    return _git("ls-files", "--error-unmatch", "--", path, cwd=root).returncode == 0


def _secrets_staged(paths: list, root: str) -> list:
    """The names of the secrets the lines staged for `paths` would add to git.

    Read hunk by hunk: an added line whose own text starts `++` reads as
    `+++` in a diff and was skipped as a header. `--text`, so a file git
    calls binary (a `.pem` marked so, a UTF-16 `.env`) is read too, and
    `--no-textconv`, so it is the file and not a rendering of it. A diff
    git could not give is not a clean one: it is reported as unchecked.
    """
    from aetheris import vault
    shown = _git_bytes("diff", "--cached", "-U0", "--no-color", "--no-ext-diff",
                       "--no-textconv", "--text", "--", *paths, cwd=root)
    if shown is None:
        return ["(the staged diff could not be read, so it was not checked)"]
    # Split at "\n" alone, as git does. `splitlines` (and text mode) also broke a
    # line at a lone "\r", a form feed or U+2028, and what followed no longer
    # began with "+". Without its NULs, UTF-16 reads as the ASCII in it.
    added, in_hunk = [], False
    for line in shown.split(b"\n"):
        if line.startswith(b"@@"):
            in_hunk = True
        elif line.startswith(b"diff --git"):
            in_hunk = False
        elif in_hunk and line.startswith(b"+"):
            added.append(line[1:].removesuffix(b"\r"))
    texts = [b"\n".join(added).replace(b"\0", b"").decode("utf-8", "replace")]
    if b"\0" in shown:
        # A secret that is not ASCII, in UTF-16: a line may start mid-character.
        texts += [line[start:].decode(encoding, "replace") for line in added
                  for start in (0, 1) for encoding in ("utf-16-le", "utf-16-be")]
    return vault.secrets_in("\n".join(texts))


def _index_file(root: str) -> str:
    said = _git("rev-parse", "--git-path", "index", cwd=root).stdout.rstrip("\n")
    return os.path.join(root, said) if said else ""


def _put_index_back(path: str, saved: bytes) -> bool:
    """Make the index `saved` again: what the person had staged, exactly - half
    a file, a rename, a conflict not yet resolved. Through `index.lock`, as git
    itself writes it, so a git running beside this one is not written over."""
    lock = path + ".lock"
    for _ in range(20):
        try:
            with open(lock, "xb") as handle:
                handle.write(saved)
            os.replace(lock, path)
            return True
        except FileExistsError:
            time.sleep(0.05)
        except OSError:
            break
    return False


def ignored(path: str) -> bool:
    """Whether git ignores `path` - so nothing written there is ever committed."""
    root = repo_root(os.path.dirname(os.path.abspath(path)) or ".")
    if not root:
        return False
    return _git("check-ignore", "-q", "--", os.path.abspath(path), cwd=root).returncode == 0


def _in_head(path: str, root: str) -> bool:
    return _git("cat-file", "-e", f"HEAD:{path}", cwd=root).returncode == 0


def tracked(path: str) -> bool:
    """Whether git is tracking this file - the question `move_file` asks."""
    root = repo_root(path)
    if not root or not _is_inside(path, root):
        return False
    return _in_index(os.path.relpath(os.path.realpath(path), os.path.realpath(root)), root)


def move(src: str, dst: str) -> str:
    """`git mv src dst`. "" when it worked, otherwise what git said."""
    root = repo_root(src)
    result = _git("mv", "--", os.path.realpath(src),
                  os.path.join(os.path.realpath(os.path.dirname(os.path.abspath(dst))),
                               os.path.basename(dst)), cwd=root)
    return "" if result.returncode == 0 else (result.stderr.strip() or "git mv failed")


# What a file held just before a tool wrote it, when that was not what HEAD
# has: the person's own uncommitted work, or an untracked file. Keyed by the
# resolved path; the value is a blob written into the object store.
#
# Without it the AI commit swept the person's uncommitted changes in with the
# AI's, and `/undo` - which puts back the parent commit's version - took both.
# The commit records the blob (`BEFORE_TRAILER`), and `undo_last` puts the
# file back exactly as it was, uncommitted work and all.
_before: dict = {}
BEFORE_TRAILER = "Aetheris-Before:"


def remember_before(paths: list) -> None:
    """Note what each of `paths` holds now, where that differs from HEAD.

    Called just before a tool writes them. A file that does not exist yet, or
    that matches HEAD exactly, needs nothing: undo already gets those right.
    """
    if not enabled():
        return
    for path in paths:
        absolute = _resolved(path)
        _before.pop(absolute, None)
        if not os.path.isfile(absolute):
            continue
        root = repo_root(absolute)
        if not root or not _is_inside(absolute, root):
            continue
        relative = os.path.relpath(os.path.realpath(absolute),
                                   os.path.realpath(root)).replace(os.sep, "/")
        # Compared as git would store it (filters applied); kept as the raw
        # bytes on disk (`--no-filters`), so what comes back is what was there.
        current = _git("hash-object", "--", relative, cwd=root).stdout.strip()
        committed = _git("rev-parse", "--verify", "--quiet", f"HEAD:{relative}",
                         cwd=root).stdout.strip()
        if current and current == committed:
            continue
        blob = _git("hash-object", "-w", "--no-filters", "--", relative,
                    cwd=root).stdout.strip()
        if blob:
            _before[absolute] = blob


def auto_commit(paths: list, tool: str, summary: str = "") -> str:
    """Commit exactly `paths`. Returns a short sha, or "" if nothing happened.

    Silent about everything ordinary - not a repository, nothing changed, git
    not installed - because none of those are the user's problem in the middle
    of a tool call. A commit that fails for a real reason returns "" too; the
    edit itself already succeeded and is still on disk.
    """
    if not enabled() or not paths:
        return ""
    root = repo_root(paths[0])
    if not root:
        return ""

    inside = []
    for path in paths:
        absolute = os.path.realpath(path)
        if _is_inside(absolute, root):
            inside.append(os.path.relpath(absolute, os.path.realpath(root)))
    if not inside:
        return ""            # a file outside the repository is not ours to commit

    # The old name of a file `move_file` has just moved is on neither the disk
    # nor the index, and one pathspec that matches nothing makes `git add`
    # refuse the whole call. It is still committed when HEAD had it: that is
    # the other half of the rename. A path git has never heard of is dropped.
    present = [p for p in inside
               if os.path.lexists(os.path.join(root, p)) or _in_index(p, root)]
    known = [p for p in inside if p in present or _in_head(p, root)]
    if not known:
        return ""

    # `git add` first: a file the tool has just created is untracked, and
    # `git commit <path>` alone will not pick it up. `-A` on the paths given
    # covers a delete as well as a create.
    index = _index_file(root)
    try:
        with open(index, "rb") as handle:
            staged_before = handle.read()
    except OSError:
        staged_before = b""             # nothing was ever staged here

    def unstage():
        if not (staged_before and _put_index_back(index, staged_before)):
            _git("rm", "-rfq", "--cached", "--ignore-unmatch", "--", *present, cwd=root)

    # A file in conflict is the person's to call resolved, and `git add` does.
    if _git("ls-files", "--unmerged", "--", *known, cwd=root).stdout:
        return ""
    if present and not stage(root, *present):
        return ""
    if not _git("diff", "--cached", "--quiet", "--", *known, cwd=root).returncode:
        return ""            # nothing actually changed; a rewrite of the same bytes

    leaked = _secrets_staged(known, root)
    if leaked:
        # Not committed, and the index as it was: the file is as the tool wrote
        # it, a secret in a commit is one `git push` from being public, and what
        # the person had staged themselves is still staged.
        unstage()
        from aetheris.config import S
        print(f"  {S.ERR}✗ not committed:{S.R} {', '.join(inside)} would put "
              f"{', '.join(leaked)} into git. {S.MUTED}The file is on disk, uncommitted - "
              f"take the value out (a .env or the environment is where it goes).{S.R}")
        return ""

    message = f"{MESSAGE_PREFIX}{tool}): {summary or ', '.join(inside)}"
    kept = []
    for path in paths:
        blob = _before.pop(_resolved(path), None)
        if blob and _is_inside(path, root):
            relative = os.path.relpath(os.path.realpath(path),
                                       os.path.realpath(root)).replace(os.sep, "/")
            kept.append(f"{BEFORE_TRAILER} {blob} {relative}")
    if kept:
        message += "\n\n" + "\n".join(kept)
    # --no-verify: a hook that rejects work in progress would strand the edit
    # uncommitted, which is the one state this exists to avoid.
    # Unsigned: an AI commit is a local checkpoint for /undo, made in the
    # middle of a tool call. With commit.gpgsign on, git asked for a
    # passphrase there - a pinentry fighting the prompt for the terminal.
    # Squash or re-sign before pushing, as with any work-in-progress commit.
    committed = _git("-c", "commit.gpgsign=false", "commit", "--no-verify", "-m", message,
                     "--", *known, cwd=root)
    if committed.returncode != 0:
        unstage()                       # a merge going on, say: git commits no single file then
        return ""
    return _git("rev-parse", "--short", "HEAD", cwd=root).stdout.strip()


# ---------------------------------------------------------------------------
# undoing
# ---------------------------------------------------------------------------

def last_ai_commit(root: str = "") -> tuple:
    """(sha, subject) if the top commit is one of ours, else ("", "")."""
    root = root or repo_root()
    if not root:
        return "", ""
    result = _git("log", "-1", "--format=%h%x00%s", cwd=root)
    if result.returncode != 0 or "\x00" not in result.stdout:
        return "", ""
    sha, subject = result.stdout.strip().split("\x00", 1)
    return (sha, subject) if subject.startswith(MESSAGE_PREFIX) else ("", "")


def undo_last() -> tuple:
    """Take back the top commit if we made it. Returns (ok, message)."""
    root = repo_root()
    if not root:
        return False, "This is not a git repository, so there is nothing to undo."

    sha, subject = last_ai_commit(root)
    if not sha:
        newest = _git("log", "-1", "--format=%s", cwd=root).stdout.strip()
        if not newest:
            return False, "There are no commits yet."
        return False, (f"The last commit is not one of mine, so I will not touch it:\n"
                       f"  {newest}")

    # --no-renames: a rename is two paths, and a commit made by `move_file`
    # listed as only its new name would be undone by deleting the file and
    # never putting the old one back.
    paths = [line for line in _git("show", "--name-only", "--no-renames", "--format=",
                                   sha, cwd=root).stdout.splitlines() if line.strip()]

    # The old name of an untracked file `move_file` moved is in no commit; only
    # its trailer says what it held. It is put back too, or it is lost. Only for
    # a move, and only a plain path inside the work tree: a trailer is text in
    # a commit message, and a cloned repository can write any it likes.
    before = _befores(sha, root)
    gone = [path for path in before if path not in paths
            and subject.startswith(f"{MESSAGE_PREFIX}move_file)") and _plain_path(path, root)]
    reappeared = [path for path in gone if os.path.lexists(os.path.join(root, path))]
    if reappeared:
        return False, (f"'{subject}' moved {', '.join(reappeared)} away, and something "
                       f"is there again now.\nMove it aside first - undoing now "
                       f"would overwrite it.")

    # Anything uncommitted in those files was written after the commit - by the
    # user, or by a tool that failed. Undoing would take it with us.
    if paths:
        dirty = _git("status", "--porcelain", "--", *paths, cwd=root).stdout
        if dirty.strip():
            # `XY path`, and X is a space for a change that is not staged - so
            # the line must not be stripped before the path is taken off it.
            changed = ", ".join(line.split(None, 1)[-1]
                                for line in dirty.splitlines() if line.strip())
            return False, (f"'{subject}' touched files that have since changed: "
                           f"{changed}.\nCommit or discard those first - undoing now "
                           f"would take them with it.")

    # --soft moves the branch and leaves the AI's version staged; each path is
    # then put back to what the parent commit had. Files the parent never had
    # are removed. Nothing outside `paths` is touched at any point. The first
    # commit of a new repository has no parent: the branch goes back to unborn.
    parent = _git("rev-parse", "--verify", "--quiet", f"{sha}^", cwd=root)
    if parent.returncode == 0:
        moved = _git("reset", "--soft", "HEAD~1", cwd=root)
    else:
        # The branch HEAD names is deleted, so it is unborn again. Never HEAD
        # itself: on a detached HEAD that removed .git/HEAD and the repository.
        branch = _git("symbolic-ref", "-q", "HEAD", cwd=root).stdout.strip()
        if not branch:
            return False, (f"'{subject}' is the first commit and HEAD is detached, so "
                           f"there is no branch to take it off. Nothing was changed.")
        moved = _git("update-ref", "-d", branch, cwd=root)
    if moved.returncode != 0:
        return False, "git refused to move the branch; nothing was changed."

    restored, removed = [], []
    for path in gone:
        held = _git_bytes("cat-file", "blob", before[path], cwd=root)
        if held is None or os.path.islink(os.path.join(root, path)):
            continue
        try:
            target = os.path.join(root, path)
            os.makedirs(os.path.dirname(target) or ".", exist_ok=True)
            with open(target, "wb") as handle:
                handle.write(held)
            restored.append(path)
        except OSError:
            pass
    for path in paths:
        existed = _git("cat-file", "-e", f"HEAD:{path}", cwd=root).returncode == 0
        if existed:
            _git("checkout", "HEAD", "--", path, cwd=root)
        else:
            _git("rm", "-f", "--quiet", "--cached", "--", path, cwd=root)
        # Written straight to disk, so only where the path really is: a trailer
        # is text a cloned repository can write, and a symlink the commit put
        # at the path would carry the write anywhere it points.
        held = _git_bytes("cat-file", "blob", before[path], cwd=root) \
            if path in before and _plain_path(path, root) \
            and not os.path.islink(os.path.join(root, path)) else None
        if held is not None:
            # What was on disk before the tool ran, uncommitted work included.
            try:
                with open(os.path.join(root, path), "wb") as handle:
                    handle.write(held)
                restored.append(path)
                continue
            except OSError:
                pass
        if existed:
            restored.append(path)
        else:
            try:
                os.remove(os.path.join(root, path))
            except OSError:
                pass
            removed.append(path)
            # The folders the write made for it go too, once nothing is in them.
            folder = os.path.dirname(path)
            while folder:
                try:
                    os.rmdir(os.path.join(root, folder))
                except OSError:
                    break
                folder = os.path.dirname(folder)

    detail = []
    if restored:
        detail.append(f"restored {', '.join(restored)}")
    if removed:
        detail.append(f"removed {', '.join(removed)}")
    if subject.startswith(f"{MESSAGE_PREFIX}move_file)") and restored and not removed:
        # Moved out of the tree: the copy outside is in no commit, and a path
        # out of a commit message is not one to delete.
        detail.append("the moved copy outside this repository was left where it is")
    return True, f"Undid '{subject}'" + (f" - {'; '.join(detail)}." if detail else ".")


def _plain_path(path: str, root: str) -> bool:
    """A relative path that stays in the work tree and out of `.git`."""
    parts = path.replace("\\", "/").split("/")
    if os.path.isabs(path) or ".." in parts or not path or parts[0].lower() == ".git":
        return False
    target = os.path.realpath(os.path.join(root, path))
    real_root = os.path.realpath(root)
    return (_is_inside(target, real_root)
            and not _is_inside(target, os.path.join(real_root, ".git")))


def _befores(sha: str, root: str) -> dict:
    """{path: blob} from a commit's `BEFORE_TRAILER` lines."""
    body = _git("log", "-1", "--format=%B", sha, cwd=root).stdout
    found = {}
    for line in body.splitlines():
        if line.startswith(BEFORE_TRAILER):
            parts = line[len(BEFORE_TRAILER):].strip().split(" ", 1)
            if len(parts) == 2 and _git("cat-file", "-e", parts[0], cwd=root).returncode == 0:
                found[parts[1]] = parts[0]
    return found


def head() -> str:
    """The current commit, or "" outside a repository."""
    root = repo_root()
    if not root:
        return ""
    result = _git("rev-parse", "HEAD", cwd=root)
    return result.stdout.strip() if result.returncode == 0 else ""


def diff_since(sha: str, max_chars: int = 12000) -> str:
    """Everything that has changed since `sha`, as a patch.

    This is what makes a review stage worth having: the model reads what it
    actually wrote rather than what it remembers writing, and those are not
    always the same thing.

    Compared against the working tree rather than HEAD, so a change a command
    made and nothing committed still shows up. A brand new *untracked* file is
    the one thing this misses - git will not diff what it has never seen.
    """
    root = repo_root()
    if not root or not sha:
        return ""
    result = _git("diff", sha, cwd=root)
    if result.returncode != 0:
        return ""
    patch = result.stdout
    if len(patch) > max_chars:
        patch = (patch[:max_chars]
                 + f"\n… (patch truncated at {max_chars} characters; "
                   "use read_file for the rest)")
    return patch


def ai_commits_since(sha: str, ns: int = 0) -> list:
    """The AI commits made on top of `sha`, newest first. [] when unknown.

    With `ns` (when the point was taken, `time.time_ns()`), only those
    committed since then: a branch switched to after the point can carry
    an older AI commit that is on top of `sha` but no turn of these made.

    `/rewind` reports these: the conversation goes back, the files do not, and
    a person who is not told that finds out from a test run.
    """
    root = repo_root()
    if not root or not sha:
        return []
    # After a branch switch, reset or pull, `sha..HEAD` names commits that
    # were never made on top of `sha` - another branch's, not these turns'.
    if _git("merge-base", "--is-ancestor", sha, "HEAD", cwd=root).returncode != 0:
        return []
    result = _git("log", f"{sha}..HEAD", "--format=%h%x00%s%x00%ar%x00%ct", cwd=root)
    if result.returncode != 0:
        return []
    commits = []
    for line in result.stdout.splitlines():
        parts = line.split("\x00")
        if len(parts) != 4 or (ns and int(parts[3] or 0) < ns // 10**9):
            continue
        parts = parts[:3]
        if parts[1].startswith(MESSAGE_PREFIX):
            commits.append({"sha": parts[0], "subject": parts[1], "when": parts[2]})
    return commits


def session_ai_commits(start: str) -> list:
    """The AI commits made since `start`, oldest first, each with the files it changed.

    `start` is HEAD as it was when the session began; "" means the repository
    had no commit then, so every commit is since. Each file is
    (path, lines added, lines removed), with None for a binary file's counts.
    """
    root = repo_root()
    if not root:
        return []
    span = [f"{start}..HEAD"] if start else ["HEAD"]
    # --no-renames: a rename is listed as `old => new`, which is no path at all,
    # so `/diff all` asked git about a file that does not exist and left the
    # moved file out. As a delete and an add, both are real paths.
    result = _git("log", "--reverse", *span, "--format=%x01%h%x00%s%x00%ar",
                  "--numstat", "--no-renames", cwd=root)
    if result.returncode != 0:
        return []
    commits = []
    for block in result.stdout.split("\x01")[1:]:
        lines = block.splitlines()
        parts = lines[0].split("\x00") if lines else []
        if len(parts) != 3 or not parts[1].startswith(MESSAGE_PREFIX):
            continue
        files = []
        for line in lines[1:]:
            fields = line.split("\t", 2)
            if len(fields) == 3:
                added = int(fields[0]) if fields[0].isdecimal() else None
                removed = int(fields[1]) if fields[1].isdecimal() else None
                files.append((fields[2], added, removed))
        commits.append({"sha": parts[0], "subject": parts[1], "when": parts[2],
                        "files": files})
    return commits


def commit_patch(sha: str, max_chars: int = 20000) -> str:
    """One commit's patch, without its message. "" when it cannot be shown."""
    root = repo_root()
    if not root or not sha:
        return ""
    result = _git("show", "--format=", "--no-color", sha, cwd=root)
    if result.returncode != 0:
        return ""
    return _cut(result.stdout, max_chars)


def net_patch(start: str, files: list, max_chars: int = 20000) -> str:
    """What `files` look like now against `start`, as one patch.

    Against the working tree, as `diff_since` is, so it is the files as they
    stand - including anything changed on top of the AI's commits since.
    """
    root = repo_root()
    if not root or not files:
        return ""
    base = start or _EMPTY_TREE
    result = _git("diff", "--no-color", base, "--", *files, cwd=root)
    if result.returncode != 0:
        return ""
    return _cut(result.stdout, max_chars)


# git's well-known id for the empty tree: a base for a diff in a repository
# whose first commit was the AI's.
_EMPTY_TREE = "4b825dc642cb6eb9a060e54bf8d69288fbee4904"


def _cut(patch: str, max_chars: int) -> str:
    if len(patch) <= max_chars:
        return patch
    return patch[:max_chars] + f"\n… (cut at {max_chars} characters)"


def recent_ai_commits(limit: int = 10) -> list:
    """The AI commits at the top of the branch, newest first."""
    root = repo_root()
    if not root:
        return []
    result = _git("log", f"-{limit}", "--format=%h%x00%s%x00%ar", cwd=root)
    commits = []
    for line in result.stdout.splitlines():
        parts = line.split("\x00")
        if len(parts) == 3 and parts[1].startswith(MESSAGE_PREFIX):
            commits.append({"sha": parts[0], "subject": parts[1], "when": parts[2]})
        elif len(parts) == 3:
            break        # stop at the first commit that is not ours
    return commits
