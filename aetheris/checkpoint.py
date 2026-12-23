"""File snapshots for `/undo` where git cannot do it.

`/undo` takes back AI commits, which needs a repository and `/autocommit` on.
Everywhere else an edit had no way back. Here every write tool's targets are
copied to `~/.aetheris/checkpoints/<workspace>/` just before it runs, and
`/undo` puts the newest checkpoint back.

The same refusal as the git path: a file that changed again after the tool
wrote it - by the person, or a later command - is not overwritten. Undo puts
back what the tool replaced, never what somebody did since.
"""

import hashlib
import json
import os
import secrets
import shutil
import time

from aetheris import paths

KEEP = 50
# shortcut: larger files are not snapshotted (undo refuses them); raise if needed.
MAX_BYTES = 10 * 1024 * 1024
# Whose checkpoints are this process's. Not its process id: a later process can
# be given that one again, and would then undo what an earlier one wrote.
_MINE = str(secrets.randbelow(10 ** 12))


def _root() -> str:
    return paths.state("checkpoints", paths.workspace_slug(os.getcwd()))


def _digest(path: str) -> str | None:
    """sha1 of the file, or None when it does not exist."""
    if not os.path.isfile(path):
        return None
    with open(path, "rb") as f:
        return hashlib.sha1(f.read()).hexdigest()


def _entries(mine: bool = False) -> list:
    """The checkpoints, oldest first: every process's, or with `mine` this one's.

    Named `<time_ns>-<_MINE>`: two sessions in one project share the directory,
    and `/undo` in one must not put back what the other wrote - the git path
    likewise takes back only this session's commits.
    """
    root = _root()
    try:
        names = [n for n in os.listdir(root) if n.replace("-", "", 1).isdecimal()]
    except OSError:
        return []
    names.sort(key=lambda n: int(n.split("-")[0]))
    if mine:
        names = [n for n in names if n.endswith(f"-{_MINE}")]
    return [os.path.join(root, n) for n in names]


def save(targets: list, tool: str) -> str:
    """Copy `targets` as they are now. Returns the checkpoint's directory, or ""."""
    if not targets:
        return ""
    entry = os.path.join(_root(), f"{time.time_ns()}-{_MINE}")
    files = []
    try:
        os.makedirs(entry, exist_ok=True)
        for i, target in enumerate(targets):
            absolute = os.path.abspath(target)
            record = {"path": absolute, "blob": None, "skipped": False}
            if os.path.isfile(absolute):
                if os.path.getsize(absolute) > MAX_BYTES:
                    record["skipped"] = True
                else:
                    record["blob"] = str(i)
                    shutil.copy2(absolute, os.path.join(entry, str(i)))
            files.append(record)
        _write_manifest(entry, {"tool": tool, "time": time.time(), "files": files})
    except OSError:
        # A snapshot that cannot be taken must not stop the edit itself.
        shutil.rmtree(entry, ignore_errors=True)
        return ""
    for old in _entries()[:-KEEP]:
        shutil.rmtree(old, ignore_errors=True)
    return entry


def seal(entry: str, head: str | None = None) -> None:
    """After the tool ran: note what it left, or drop a checkpoint of nothing.

    `head` is the commit the files sit on in git mode, where the copy is kept
    only for a write no AI commit covers (see `newest_head`).
    """
    if not entry:
        return
    manifest = _read_manifest(entry)
    if manifest is None:
        return
    if head is not None:
        manifest["head"] = head
    changed = False
    for record in manifest["files"]:
        record["after"] = _digest(record["path"])
        before = (_digest(os.path.join(entry, record["blob"]))
                  if record["blob"] else None)
        changed = changed or record["skipped"] or record["after"] != before
    if not changed:
        # The tool failed or wrote the same bytes: nothing to undo.
        shutil.rmtree(entry, ignore_errors=True)
        return
    _write_manifest(entry, manifest)


def drop(entry: str) -> None:
    """Forget a copy that something else - an AI commit - can now undo."""
    if entry:
        shutil.rmtree(entry, ignore_errors=True)


def set_aside_newest() -> None:
    """Drop this session's newest checkpoint, which `undo_last` has refused.

    In a repository it would otherwise stand in front of every AI commit
    below it, refused again on each `/undo`.
    """
    entries = _entries(mine=True)
    if entries:
        shutil.rmtree(entries[-1], ignore_errors=True)


def available() -> int:
    return len(_entries(mine=True))


def taken_since(ns: int) -> int:
    """How many of this session's checkpoints were taken at or after `ns`."""
    return sum(1 for entry in _entries(mine=True)
               if int(os.path.basename(entry).split("-")[0]) >= ns)


def newest_head() -> str | None:
    """The commit this session's newest checkpoint was taken on.

    None when there is no checkpoint; "" for one taken outside git. `/undo`
    in a repository takes this copy back first while HEAD is still there:
    then it is newer than any AI commit.
    """
    entries = _entries(mine=True)
    if not entries:
        return None
    manifest = _read_manifest(entries[-1]) or {}
    return str(manifest.get("head") or "")


# Set by `undo_last` when it stopped halfway: the newest checkpoint now holds
# only what is still to go back, so `/undo` keeps it in front to finish.
unfinished = False


def undo_last() -> tuple:
    """Put back this session's newest checkpoint. Returns (ok, message)."""
    global unfinished
    unfinished = False
    entries = _entries(mine=True)
    if not entries:
        return False, "There are no checkpoints from this session to undo."
    entry = entries[-1]
    manifest = _read_manifest(entry)
    if manifest is None:
        shutil.rmtree(entry, ignore_errors=True)
        return False, "The newest checkpoint was unreadable and has been removed."
    for record in manifest["files"]:
        if record["skipped"]:
            return False, (f"{record['path']} was too large to snapshot, so "
                           f"{manifest['tool']} cannot be undone.")
        if "after" not in record:
            # Never sealed - the session ended inside the tool - so whether
            # the file has changed since cannot be told: not overwritten.
            return False, (f"{manifest['tool']} did not finish recording what it wrote to "
                           f"{record['path']}, so I will not overwrite it.")
        if _digest(record["path"]) != record["after"]:
            return False, (f"{record['path']} changed after {manifest['tool']} "
                           "wrote it, so I will not overwrite it.")
    restored = []
    for record in manifest["files"]:
        # Through a symlink to the file it names: replacing the link with a
        # plain file would leave the tool's text in the real one.
        path = os.path.realpath(record["path"])
        temporary = path + ".aetheris-undo"
        try:
            if record["blob"] is None:
                if os.path.isfile(path):
                    os.remove(path)
            else:
                os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
                shutil.copy2(os.path.join(entry, record["blob"]), temporary)
                os.replace(temporary, path)
        except OSError as e:
            # Half put back: say which, so nobody has to diff to find out. The
            # checkpoint keeps only what is left, so the next /undo finishes it
            # rather than refusing the files already back as "changed since".
            if os.path.exists(temporary):
                os.remove(temporary)
            manifest["files"] = manifest["files"][len(restored):]
            try:
                _write_manifest(entry, manifest)
                unfinished = True
            except OSError:
                pass        # the same full disk: still say what went back
            back = ", ".join(_shown(p) for p in restored) or "nothing"
            rest = ", ".join(_shown(r["path"]) for r in manifest["files"])
            then = " Run /undo again to finish." if unfinished else ""
            return False, (f"Could not finish undoing {manifest['tool']}: {e.strerror or e}. "
                           f"Put back: {back}. Still as {manifest['tool']} left them: {rest}.{then}")
        restored.append(record["path"])
    shutil.rmtree(entry, ignore_errors=True)
    names = ", ".join(_shown(r["path"]) for r in manifest["files"])
    return True, f"Undid {manifest['tool']}: {names}"


def _shown(path: str) -> str:
    try:
        return os.path.relpath(path)
    except ValueError:              # another drive on Windows
        return path


def _write_manifest(entry: str, manifest: dict) -> None:
    from aetheris import atomic
    atomic.write_json(os.path.join(entry, "manifest.json"), manifest)


def _read_manifest(entry: str) -> dict | None:
    try:
        with open(os.path.join(entry, "manifest.json"), encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return None
