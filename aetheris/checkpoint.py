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
import shutil
import time

from aetheris import paths

KEEP = 50
# shortcut: larger files are not snapshotted (undo refuses them); raise if needed.
MAX_BYTES = 10 * 1024 * 1024


def _root() -> str:
    return paths.state("checkpoints", paths.workspace_slug(os.getcwd()))


def _digest(path: str) -> str | None:
    """sha1 of the file, or None when it does not exist."""
    if not os.path.isfile(path):
        return None
    with open(path, "rb") as f:
        return hashlib.sha1(f.read()).hexdigest()


def _entries() -> list:
    root = _root()
    try:
        names = sorted(n for n in os.listdir(root) if n.isdigit())
    except OSError:
        return []
    return [os.path.join(root, n) for n in names]


def save(targets: list, tool: str) -> str:
    """Copy `targets` as they are now. Returns the checkpoint's directory, or ""."""
    if not targets:
        return ""
    entry = os.path.join(_root(), str(time.time_ns()))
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


def seal(entry: str) -> None:
    """After the tool ran: note what it left, or drop a checkpoint of nothing."""
    if not entry:
        return
    manifest = _read_manifest(entry)
    if manifest is None:
        return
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


def available() -> int:
    return len(_entries())


def undo_last() -> tuple:
    """Put back the newest checkpoint. Returns (ok, message)."""
    entries = _entries()
    if not entries:
        return False, "There are no checkpoints to undo."
    entry = entries[-1]
    manifest = _read_manifest(entry)
    if manifest is None:
        shutil.rmtree(entry, ignore_errors=True)
        return False, "The newest checkpoint was unreadable and has been removed."
    for record in manifest["files"]:
        if record["skipped"]:
            return False, (f"{record['path']} was too large to snapshot, so "
                           f"{manifest['tool']} cannot be undone.")
        if "after" in record and _digest(record["path"]) != record["after"]:
            return False, (f"{record['path']} changed after {manifest['tool']} "
                           "wrote it, so I will not overwrite it.")
    for record in manifest["files"]:
        path = record["path"]
        if record["blob"] is None:
            if os.path.isfile(path):
                os.remove(path)
            continue
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        temporary = path + ".aetheris-undo"
        shutil.copy2(os.path.join(entry, record["blob"]), temporary)
        os.replace(temporary, path)
    shutil.rmtree(entry, ignore_errors=True)
    names = ", ".join(os.path.relpath(r["path"]) for r in manifest["files"])
    return True, f"Undid {manifest['tool']}: {names}"


def _write_manifest(entry: str, manifest: dict) -> None:
    from aetheris import atomic
    atomic.write_json(os.path.join(entry, "manifest.json"), manifest)


def _read_manifest(entry: str) -> dict | None:
    try:
        with open(os.path.join(entry, "manifest.json"), encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return None
