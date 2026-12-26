"""Write a file so that a crash can never leave half of it behind.

The pattern is always the same: write the new contents to a temporary file in
the same directory, then `os.replace` it over the target. `os.replace` is atomic
on POSIX and on Windows, so a reader either sees the whole old file or the whole
new one - never a truncated mixture of the two.

`open(path, "w")` truncates first and writes second. Losing power, or being
killed, in between leaves an empty or half-written file. For a session
transcript that is an afternoon's conversation gone; for `providers.json` it is
the API key gone.

The temporary file is created with owner-only permissions and can be asked to
keep them, so a file holding a secret is never briefly readable by anyone else -
which is what `open()` followed by `chmod` leaves it as.

Stdlib only: this is imported by modules that load before anything else.
"""

import json
import os
import tempfile

# It can only be read by setting it. Done once, as this loads and before there are
# threads - and set to the strict side meanwhile, for a program that has some.
_UMASK = os.umask(0o077)
os.umask(_UMASK)


def write_text(path: str, data: str, private: bool = False,
               encoding: str = "utf-8") -> None:
    """Replace `path` with `data`, all at once or not at all.

    With `private=True` the file ends up readable only by its owner, and was
    never readable by anyone else at any point in between. `encoding` is for a
    file somebody else owns that is not UTF-8; this program's own are.
    """
    if os.path.islink(path):
        # `os.replace` over a link replaces the link: the file it pointed at
        # kept its old contents and the link became a separate copy. The file
        # being written is the one the link names, so that is what is replaced.
        path = os.path.realpath(path)
    directory = os.path.dirname(os.path.abspath(path)) or "."
    os.makedirs(directory, exist_ok=True)

    # mkstemp creates the file 0600, so a secret starts out private and the
    # umask never gets a say in it.
    handle, temporary = tempfile.mkstemp(dir=directory, prefix=".tmp-",
                                         suffix=os.path.basename(path))
    try:
        with os.fdopen(handle, "w", encoding=encoding, newline="\n") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())    # the bytes, not just the rename, must survive
        if not private:
            _relax(temporary, path)
        os.replace(temporary, path)
    except BaseException:
        try:
            os.unlink(temporary)
        except OSError:
            pass
        raise


def write_json(path: str, data, private: bool = False, indent: int = 2, check: bool = True) -> str:
    """Serialise first, write second - a value that will not encode writes nothing.

    Returns where the file that was there is kept, when nobody could have read
    it, and "" otherwise. `check` False is for a session: only the harness
    writes one, and it is not worth reading again on every save.
    """
    text = json.dumps(data, ensure_ascii=False, indent=indent) + "\n"
    kept = _set_aside(path, type(data), private) if check else ""
    try:
        write_text(path, text, private=private)
    except BaseException:
        # Put back: gone, it would be taken for one that somebody deleted.
        if kept and not os.path.exists(path):
            os.replace(kept, os.path.realpath(path))
        raise
    return kept


def _set_aside(path: str, kind: type, private: bool) -> str:
    """Move a file that does not read as a JSON `kind` out of the way of a write.

    These files are edited by hand, and whoever loads one takes a comma too many
    for an empty file. What is written next then holds none of what was there -
    every memory, every API key - so the file is kept beside the new one. One
    that is there and may not be read is an error: it is not known to be damaged.
    """
    path = os.path.realpath(path)
    try:
        with open(path, "rb") as f:
            raw = f.read()
    except FileNotFoundError:
        return ""
    try:
        if not raw.strip() or isinstance(json.loads(raw.decode("utf-8-sig")), kind):
            return ""
    except ValueError:
        pass
    kept, number = f"{path}.unreadable", 2
    while os.path.exists(kept):
        kept, number = f"{path}.unreadable-{number}", number + 1
    os.replace(path, kept)
    if private:
        try:
            os.chmod(kept, 0o600)
        except OSError:
            pass
    return kept


# Not `.bak`: that is what people call the copies they make themselves.
BACKUP = ".last-good"


def read_object(path: str):
    """The JSON object in a file, {} when it is not there, None when it does not read."""
    try:
        with open(path, "r", encoding="utf-8-sig") as f:
            data = json.load(f)
    except FileNotFoundError:
        return {}
    except Exception:
        return None
    return data if isinstance(data, dict) else None


def back_up(path: str, data: dict) -> None:
    """Keep `data`, which `path` holds, beside it for the day it does not read."""
    try:
        if not os.path.exists(path + BACKUP) or read_object(path + BACKUP) != data:
            write_json(path + BACKUP, data, private=True, check=False)
    except Exception:
        pass                    # a home that cannot be written still works


def forget_copy(path: str) -> None:
    """Drop the copy of a file that was deleted: it was meant to be, tokens and all."""
    if not os.path.lexists(path):
        try:
            os.unlink(path + BACKUP)
        except OSError:
            pass


def read_or_backup(path: str, renew: bool = True) -> tuple:
    """(what a file edited by hand says, what is wrong with it).

    A comma too many used to undo all of it - every deny rule, the sandbox. So
    it is copied each time it reads well, and when it does not the copy is
    used, and said to be. With no copy either there is only what is wrong, and
    None. Raises FileNotFoundError: one that was deleted was meant to be.
    """
    try:
        with open(path, "r", encoding="utf-8-sig") as f:
            data = json.load(f)
        problem = "" if isinstance(data, dict) else "it does not hold a JSON object"
    except FileNotFoundError:
        raise
    except Exception as error:
        problem = str(error) or type(error).__name__
    if not problem:
        if renew:
            back_up(path, data)
        return data, ""
    problem = f"{path} cannot be read ({problem})"
    if os.path.exists(path + BACKUP):
        copy = read_object(path + BACKUP)
        if copy is not None:
            return copy, f"{problem}, so the copy from when it last could is used: {path}{BACKUP}"
    return None, problem


def _relax(temporary: str, target: str) -> None:
    """Give an ordinary file the permissions it should have.

    An existing file keeps the mode it already has, so a file someone chmodded
    does not quietly revert. A new one gets what `open` would have given it.
    """
    try:
        mode = os.stat(target).st_mode & 0o777
    except OSError:
        mode = 0o666 & ~_UMASK
    try:
        os.chmod(temporary, mode)
    except OSError:
        pass
