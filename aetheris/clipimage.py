"""A picture from the system clipboard, saved as a PNG for the next message.

Ctrl+V at the prompt (`promptkeys.bindings`) asks here first. A copied
screenshot comes back as a file that rides on the message the way `@shot.png`
does; anything else - text, nothing, no clipboard at all - comes back as "" and
the key goes on to paste text exactly as it did before.

There is no clipboard over SSH or on a machine without a display, so on Linux
a reader is only offered when `WAYLAND_DISPLAY` or `DISPLAY` says there is one.
Nothing here raises: a reader that is missing, fails or hangs is no image.
"""

import os
import re
import subprocess
import sys
import time

from aetheris import paths

TIMEOUT = 3.0          # seconds a reader gets before it counts as no image
PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
OUT = "{out}"          # in an argv: the reader writes the file itself

# Windows: the clipboard image is a .NET object, saved by PowerShell itself.
_POWERSHELL = (
    "Add-Type -AssemblyName System.Windows.Forms, System.Drawing;"
    "$i = [System.Windows.Forms.Clipboard]::GetImage();"
    "if ($i) { $i.Save('" + OUT + "', [System.Drawing.Imaging.ImageFormat]::Png) }")
_OSASCRIPT_HEX = re.compile(rb"\xc2\xabdata PNGf([0-9A-Fa-f]+)\xc2\xbb")


def readers() -> list:
    """The argv of each reader this machine has, in the order to try them."""
    candidates = []
    if os.name == "nt":
        candidates.append(["powershell", "-NoProfile", "-STA", "-Command", _POWERSHELL])
    elif sys.platform == "darwin":
        candidates.append(["pngpaste", "-"])
        candidates.append(["osascript", "-e", "the clipboard as «class PNGf»"])
    else:
        if os.environ.get("WAYLAND_DISPLAY"):
            candidates.append(["wl-paste", "--no-newline", "--type", "image/png"])
        if os.environ.get("DISPLAY"):
            candidates.append(["xclip", "-selection", "clipboard", "-t", "image/png", "-o"])
    return [argv for argv in candidates if paths.which(argv[0])]


def _png_bytes(stdout: bytes) -> bytes:
    """What a reader printed, as PNG bytes - osascript prints them as hex."""
    found = _OSASCRIPT_HEX.search(stdout or b"")
    if found:
        try:
            return bytes.fromhex(found.group(1).decode("ascii"))
        except ValueError:
            return b""
    return stdout or b""


def _is_png(path: str) -> bool:
    # The bytes, not the name: the file is called .png whatever was in it.
    try:
        with open(path, "rb") as handle:
            return handle.read(8) == PNG_SIGNATURE
    except OSError:
        return False


def _run_reader(argv, capture_output=True, timeout=TIMEOUT):
    """`subprocess.run` for a reader, but a timeout kills all it started too."""
    process = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                               stderr=subprocess.DEVNULL,
                               start_new_session=(os.name != "nt"),
                               creationflags=getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0))
    try:
        stdout, _ = process.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        from aetheris import shell_session
        shell_session.kill_process_tree(process)
        try:
            process.wait(timeout=1)
        except Exception:
            pass
        raise
    return subprocess.CompletedProcess(argv, process.returncode, stdout=stdout, stderr=b"")


def grab(directory: str, runner=None, candidates=None) -> str:
    """A new PNG holding the clipboard's picture, or "" when there is none."""
    if candidates is None:
        candidates = readers()
    if runner is None:
        runner = _run_reader
    if not candidates:
        return ""
    try:
        os.makedirs(directory, exist_ok=True)
    except OSError:
        return ""
    path = os.path.join(directory, f"clip-{time.strftime('%Y%m%d-%H%M%S')}-{os.getpid()}"
                                   f"-{time.monotonic_ns() % 100000}.png")
    for argv in candidates:
        # OUT sits in a single-quoted PowerShell string, where `'` is written
        # `''`: a home like C:\Users\O'Brien ended the string early.
        quoted = path.replace("'", "''") if os.path.basename(argv[0]).lower().startswith(
            ("powershell", "pwsh")) else path
        argv = [part.replace(OUT, quoted) for part in argv]
        try:
            done = runner(argv, capture_output=True, timeout=TIMEOUT)
        except (OSError, subprocess.SubprocessError):
            _discard(path)
            continue
        if done.returncode != 0:
            _discard(path)             # a reader may have written part of it
            continue
        if not os.path.exists(path):
            data = _png_bytes(done.stdout)
            if not data:
                continue
            try:
                with open(path, "wb") as handle:
                    handle.write(data)
            except OSError:
                return ""
        if _is_png(path):
            return path
        _discard(path)                 # text, or something that is not a picture
    return ""


def _discard(path: str) -> None:
    try:
        os.remove(path)
    except OSError:
        pass
