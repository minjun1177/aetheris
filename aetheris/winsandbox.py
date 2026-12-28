"""The Windows half of the sandbox: a low-integrity process, over ctypes.

A process whose token is at Low integrity (S-1-16-4096) cannot write to an
object labelled Medium or higher, which is what everything a user owns is by
default. So the directories it may write get a low mandatory label for as long
as the sandbox is in use, and the label each had before is written to
`sandbox-labels.json` in the state directory so that turning the sandbox off,
exiting, or the next start puts it back - a crash must not leave a project
directory permanently low.

Network access is NOT blocked: a low-integrity token cannot be denied the
network without an AppContainer, and `/doctor` says so.

Importable on any OS (ctypes' Windows names are touched only inside the
functions that need them), so the label bookkeeping is tested everywhere with
the two Win32-facing calls (`get`, `set`) swapped for fakes. The process
creation can only be exercised on Windows - CI's Windows job does.
"""

import json
import os
import re
import subprocess
import threading
import time

LOW, MEDIUM = "L", "M"
LOW_SID = "S-1-16-4096"


# -- mandatory labels ---------------------------------------------------------

def _icacls(*arguments) -> str:
    done = subprocess.run(("icacls", *arguments), capture_output=True, text=True,
                          errors="replace", stdin=subprocess.DEVNULL, timeout=120)
    return done.stdout or ""


def _get_label(path: str):
    """The mandatory level on `path` as a letter, or None when it has no label.

    Read from `icacls`' listing. shortcut: the account name in that line is
    localized on some Windows installs, so there it reads as no label and the
    restore sets Medium, which is what an unlabelled object behaves as anyway.
    """
    found = re.search(r"Mandatory Label\\(\w+) Mandatory Level", _icacls(path))
    return found.group(1)[0].upper() if found else None


def _set_label(path: str, level) -> None:
    """Label `path` and everything under it. None means back to unlabelled,
    which `icacls` cannot spell, so it is Medium - the same behaviour."""
    inherit = "(OI)(CI)" if os.path.isdir(path) else ""      # a file takes no inheritance
    _icacls(path, "/setintegritylevel", f"{inherit}{level or MEDIUM}", "/T", "/C", "/Q")


class Labels:
    """Which directories carry a low label, and what they carried before."""

    def __init__(self, store: str, get=_get_label, set=_set_label):
        self.store, self.get, self.set = store, get, set
        self._lock = threading.Lock()

    def _load(self) -> dict:
        try:
            with open(self.store, "r", encoding="utf-8") as handle:
                data = json.load(handle)
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            return {}

    def _save(self, memory: dict) -> None:
        if not memory:
            try:
                os.remove(self.store)
            except OSError:
                pass
            return
        os.makedirs(os.path.dirname(self.store) or ".", exist_ok=True)
        with open(self.store, "w", encoding="utf-8") as handle:
            json.dump(memory, handle)

    def apply(self, directories) -> None:
        """Label each directory low, remembering the label it had - unless this
        or an earlier run already did, whose memory is the true original."""
        with self._lock:
            memory = self._load()
            for directory in directories:
                if directory in memory:
                    continue
                memory[directory] = self.get(directory)
                self._save(memory)          # before the change: a crash in it is still undone
                self.set(directory, LOW)

    def restore(self) -> None:
        """Put every remembered label back. One that cannot be is kept for next time."""
        with self._lock:
            memory = self._load()
            for directory in list(memory):
                if not os.path.exists(directory):
                    memory.pop(directory)
                    continue
                try:
                    self.set(directory, memory[directory])
                    memory.pop(directory)
                except Exception:
                    pass
            self._save(memory)


_labels = None


def labels() -> Labels:
    global _labels
    if _labels is None:
        from aetheris import paths
        _labels = Labels(paths.state("sandbox-labels.json"))
    return _labels


def restore_all() -> None:
    """For `/set SANDBOX off`, exit and the next start."""
    try:
        labels().restore()
        # Last, and only once no directory is low any more: until then this is
        # all that keeps a `.git` where it is.
        if not os.path.exists(labels().store):
            let_go()
    except Exception:
        pass


# -- a .git that stays where it is ----------------------------------------------

_held: dict = {}                   # normalised path -> an open handle on it
_holding = threading.Lock()


def hold(paths) -> None:
    """Keep each of `paths` (a repository's `.git`) from being renamed, moved or
    deleted for as long as this program runs. Raises OSError when one cannot be.

    A label does not: Windows lets whoever may delete the children of a folder
    rename one, whatever the child's own label says, and the project's folder is
    the sandbox's to write. (Nor would taking that right away: the folder is low,
    so a command could give it back to itself.) A handle that does not share
    deletion does, against anybody and by whichever call, and so does it for the
    folders above. What is in `.git` can be written by git outside as before.

    Commands end with this program, by their job, so none is left without it.
    """
    import ctypes
    from ctypes import wintypes
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
                                   wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
    kernel.CreateFileW.restype = wintypes.HANDLE
    with _holding:
        for path in paths:
            key = os.path.normcase(os.path.abspath(path))
            if key in _held:
                continue
            # FILE_LIST_DIRECTORY, for sharing is not looked at when only
            # attributes are asked for; shared to read and write, not to delete;
            # OPEN_EXISTING; BACKUP_SEMANTICS, which a folder needs, and
            # OPEN_REPARSE_POINT: a link itself, not what it leads to.
            handle = kernel.CreateFileW(path, 0x1, 0x1 | 0x2, None, 3, 0x02000000 | 0x00200000, None)
            if handle in (None, wintypes.HANDLE(-1).value):
                raise OSError(f"the Windows sandbox could not keep {path} in its place "
                              f"(error {ctypes.get_last_error()}), so the command was not run")
            _held[key] = handle


def let_go(folder: str = "") -> None:
    """Let go of what `hold` keeps: all of it, or what is in `folder` alone."""
    # `sandbox.writable_dirs` hands over real paths; a home may come as `RUNNER~1`.
    inside = os.path.join(os.path.normcase(os.path.realpath(folder)), "") if folder else ""
    with _holding:
        for key in [key for key in _held if key.startswith(inside)]:
            _close(_held.pop(key))


# -- the process ----------------------------------------------------------------

def command_line(command) -> str:
    """One command line: a string runs through cmd.exe as `shell=True` would."""
    if isinstance(command, str):
        # The outer quotes are CPython's: cmd /c strips them, so a command that
        # starts with a quoted path keeps its own.
        return f'{os.environ.get("COMSPEC", "cmd.exe")} /c "{command}"'
    return subprocess.list2cmdline(list(command))


def _environment_block(env: dict) -> str:
    return "".join(f"{key}={value}\0" for key, value in sorted(env.items(), key=lambda kv: kv[0].upper())) + "\0"


def _close(handle) -> None:
    import ctypes
    from ctypes import wintypes
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel.CloseHandle(handle)


class Process:
    """What `subprocess.Popen` offers that the rest of the harness uses."""

    def __init__(self, handle, pid, job, stdin, stdout, stderr):
        self._handle, self.pid, self._job = handle, pid, job
        self.stdin, self.stdout, self.stderr = stdin, stdout, stderr
        self.returncode = None

    def _release(self, job: bool = False) -> None:
        """Close the process handle once it is done, and the job handle too when killed.

        Closing the job kills what is left in it, so a normal exit leaves it
        open: a command that backgrounded something keeps it.
        """
        if self._handle:
            _close(self._handle)
            self._handle = None
        if job and self._job:
            _close(self._job)
            self._job = None

    def poll(self):
        import ctypes
        from ctypes import wintypes
        if self.returncode is None and self._handle:
            kernel = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
            if kernel.WaitForSingleObject(self._handle, 0) == 0:       # WAIT_OBJECT_0
                code = wintypes.DWORD()
                kernel.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
                kernel.GetExitCodeProcess(self._handle, ctypes.byref(code))
                self.returncode = code.value
                self._release()
        return self.returncode

    def wait(self, timeout=None):
        end = None if timeout is None else time.time() + timeout
        while self.poll() is None:
            if end is not None and time.time() >= end:
                raise subprocess.TimeoutExpired("sandboxed process", timeout)
            time.sleep(0.02)
        return self.returncode

    def kill(self):
        import ctypes
        from ctypes import wintypes
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.TerminateJobObject.argtypes = [wintypes.HANDLE, wintypes.UINT]
        kernel.TerminateProcess.argtypes = [wintypes.HANDLE, wintypes.UINT]
        if self._job:
            kernel.TerminateJobObject(self._job, 1)
        if self._handle:
            kernel.TerminateProcess(self._handle, 1)
        self._release(job=True)
        if self.returncode is None:
            self.returncode = 1

    terminate = kill

    def communicate(self, input=None, timeout=None):
        results = {}

        def read(name, stream):
            results[name] = stream.read() if stream is not None else None

        readers = [threading.Thread(target=read, args=(n, s), daemon=True)
                   for n, s in (("out", self.stdout), ("err", self.stderr))]
        for reader in readers:
            reader.start()
        if self.stdin is not None:
            try:
                if input:
                    self.stdin.write(input)
                self.stdin.close()
            except OSError:
                pass
        self.wait(timeout)
        for reader in readers:
            reader.join(timeout)
        return results.get("out"), results.get("err")


def protect(paths, get=_get_label, set=_set_label) -> None:
    """Put `paths` (a repository's `.git`) back to Medium inside a low-labelled
    project, so a Low process cannot write in them; what is made in there later
    inherits it. See `sandbox.protected_paths`; the restore of the project puts
    them back too. One that is Medium is left: this is a walk over every object."""
    for path in paths:
        if get(path) != MEDIUM:
            set(path, MEDIUM)


def popen(command, writable, env, cwd=None, stdin=None, stdout=None, stderr=None,
          protected=(), **_ignored):
    """Start `command` at Low integrity with the three pipes the harness reads.

    Holds `protected` in its place, labels `writable`, then `protected` back to
    Medium. `stdin` /
    `stdout` / `stderr` are `subprocess.PIPE` or `subprocess.DEVNULL`; anything
    else is treated as DEVNULL.
    """
    import ctypes
    import msvcrt
    import _winapi
    from ctypes import wintypes

    hold(protected)
    labels().apply(writable)
    protect(protected)

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    advapi = ctypes.WinDLL("advapi32", use_last_error=True)
    for function, argtypes in (
        (kernel.GetCurrentProcess, []),
        (kernel.CloseHandle, [wintypes.HANDLE]),
        (kernel.ResumeThread, [wintypes.HANDLE]),
        (kernel.CreateJobObjectW, [wintypes.LPVOID, wintypes.LPCWSTR]),
        (kernel.AssignProcessToJobObject, [wintypes.HANDLE, wintypes.HANDLE]),
        (kernel.SetInformationJobObject, [wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD]),
        (kernel.LocalFree, [wintypes.HANDLE]),
        (advapi.OpenProcessToken, [wintypes.HANDLE, wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE)]),
        (advapi.DuplicateTokenEx, [wintypes.HANDLE, wintypes.DWORD, wintypes.LPVOID, ctypes.c_int,
                                   ctypes.c_int, ctypes.POINTER(wintypes.HANDLE)]),
        (advapi.ConvertStringSidToSidW, [wintypes.LPCWSTR, ctypes.POINTER(wintypes.LPVOID)]),
        (advapi.GetLengthSid, [wintypes.LPVOID]),
        (advapi.SetTokenInformation, [wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD]),
    ):
        function.argtypes = argtypes
    kernel.GetCurrentProcess.restype = wintypes.HANDLE
    kernel.CreateJobObjectW.restype = wintypes.HANDLE
    kernel.LocalFree.restype = wintypes.HANDLE
    advapi.GetLengthSid.restype = wintypes.DWORD

    def fail(what):
        raise OSError(f"the Windows sandbox could not start the command ({what}, error {ctypes.get_last_error()})")

    # A primary token for this user, lowered to Low integrity.
    own = wintypes.HANDLE()
    if not advapi.OpenProcessToken(kernel.GetCurrentProcess(), 0x0002 | 0x0001 | 0x0080, ctypes.byref(own)):
        fail("OpenProcessToken")                         # DUPLICATE | QUERY | ADJUST_DEFAULT
    low = wintypes.HANDLE()
    try:
        if not advapi.DuplicateTokenEx(own, 0x02000000, None, 2, 1, ctypes.byref(low)):   # MAXIMUM_ALLOWED, impersonation, primary
            fail("DuplicateTokenEx")
    finally:
        kernel.CloseHandle(own)

    sid = wintypes.LPVOID()
    if not advapi.ConvertStringSidToSidW(LOW_SID, ctypes.byref(sid)):
        fail("ConvertStringSidToSid")

    class SidAndAttributes(ctypes.Structure):
        _fields_ = [("Sid", wintypes.LPVOID), ("Attributes", wintypes.DWORD)]

    label = SidAndAttributes(sid, 0x20)                    # SE_GROUP_INTEGRITY
    if not advapi.SetTokenInformation(low, 25, ctypes.byref(label),
                                      ctypes.sizeof(label) + advapi.GetLengthSid(sid)):   # TokenIntegrityLevel
        fail("SetTokenInformation")

    # Pipes: the harness keeps one end of each, the child gets the other, inheritable.
    me = _winapi.GetCurrentProcess()
    opened, child_ends, keep = [], {}, {}
    try:
        for name, mode in (("stdin", stdin), ("stdout", stdout), ("stderr", stderr)):
            if mode == subprocess.PIPE:
                read, write = _winapi.CreatePipe(None, 0)
                ours, theirs = (write, read) if name == "stdin" else (read, write)
                keep[name] = ours
                child_ends[name] = _winapi.DuplicateHandle(me, theirs, me, 0, True, 2)  # DUPLICATE_SAME_ACCESS
                _winapi.CloseHandle(theirs)
            else:
                null = _winapi.CreateFile(os.devnull, 0x80000000 | 0x40000000, 3, 0, 3, 0, 0)
                child_ends[name] = _winapi.DuplicateHandle(me, null, me, 0, True, 2)
                _winapi.CloseHandle(null)
        opened = list(child_ends.values())

        class StartupInfo(ctypes.Structure):
            _fields_ = [("cb", wintypes.DWORD), ("lpReserved", wintypes.LPWSTR), ("lpDesktop", wintypes.LPWSTR),
                        ("lpTitle", wintypes.LPWSTR), ("dwX", wintypes.DWORD), ("dwY", wintypes.DWORD),
                        ("dwXSize", wintypes.DWORD), ("dwYSize", wintypes.DWORD),
                        ("dwXCountChars", wintypes.DWORD), ("dwYCountChars", wintypes.DWORD),
                        ("dwFillAttribute", wintypes.DWORD), ("dwFlags", wintypes.DWORD),
                        ("wShowWindow", wintypes.WORD), ("cbReserved2", wintypes.WORD),
                        ("lpReserved2", wintypes.LPVOID), ("hStdInput", wintypes.HANDLE),
                        ("hStdOutput", wintypes.HANDLE), ("hStdError", wintypes.HANDLE)]

        class ProcessInfo(ctypes.Structure):
            _fields_ = [("hProcess", wintypes.HANDLE), ("hThread", wintypes.HANDLE),
                        ("dwProcessId", wintypes.DWORD), ("dwThreadId", wintypes.DWORD)]

        startup = StartupInfo()
        startup.cb = ctypes.sizeof(startup)
        startup.dwFlags = 0x100 | 0x1                      # USESTDHANDLES | USESHOWWINDOW (hidden: wShowWindow 0)
        startup.hStdInput, startup.hStdOutput, startup.hStdError = (
            child_ends["stdin"], child_ends["stdout"], child_ends["stderr"])
        info = ProcessInfo()
        advapi.CreateProcessAsUserW.argtypes = [
            wintypes.HANDLE, wintypes.LPCWSTR, wintypes.LPWSTR, wintypes.LPVOID, wintypes.LPVOID,
            wintypes.BOOL, wintypes.DWORD, wintypes.LPVOID, wintypes.LPCWSTR,
            ctypes.POINTER(StartupInfo), ctypes.POINTER(ProcessInfo)]
        block = ctypes.create_unicode_buffer(_environment_block(env), len(_environment_block(env)))
        line = ctypes.create_unicode_buffer(command_line(command))
        # CREATE_SUSPENDED so the job holds it before it runs a line; NEW_PROCESS_GROUP, UNICODE_ENVIRONMENT, NO_WINDOW.
        flags = 0x4 | 0x200 | 0x400 | 0x08000000
        if not advapi.CreateProcessAsUserW(low, None, line, None, None, True, flags, block,
                                           cwd or os.getcwd(), ctypes.byref(startup), ctypes.byref(info)):
            fail("CreateProcessAsUser")
    except BaseException:
        for handle in keep.values():
            _winapi.CloseHandle(handle)
        raise
    finally:
        for handle in opened:
            _winapi.CloseHandle(handle)
        kernel.CloseHandle(low)
        kernel.LocalFree(sid)

    # A job that kills the tree when the harness lets go of it. Not fatal if the
    # process is already in a job that forbids nesting: taskkill /T still ends it.
    job = kernel.CreateJobObjectW(None, None)

    class Limits(ctypes.Structure):
        _fields_ = [("PerProcessUserTimeLimit", ctypes.c_int64), ("PerJobUserTimeLimit", ctypes.c_int64),
                    ("LimitFlags", wintypes.DWORD), ("MinimumWorkingSetSize", ctypes.c_size_t),
                    ("MaximumWorkingSetSize", ctypes.c_size_t), ("ActiveProcessLimit", wintypes.DWORD),
                    ("Affinity", ctypes.c_size_t), ("PriorityClass", wintypes.DWORD),
                    ("SchedulingClass", wintypes.DWORD)]

    class Counters(ctypes.Structure):
        _fields_ = [(n, ctypes.c_uint64) for n in ("a", "b", "c", "d", "e", "f")]

    class Extended(ctypes.Structure):
        _fields_ = [("Basic", Limits), ("Io", Counters), ("ProcessMemoryLimit", ctypes.c_size_t),
                    ("JobMemoryLimit", ctypes.c_size_t), ("PeakProcessMemoryUsed", ctypes.c_size_t),
                    ("PeakJobMemoryUsed", ctypes.c_size_t)]

    extended = Extended()
    extended.Basic.LimitFlags = 0x2000                      # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    if not (job and kernel.SetInformationJobObject(job, 9, ctypes.byref(extended), ctypes.sizeof(extended))
            and kernel.AssignProcessToJobObject(job, info.hProcess)):
        job = None
    kernel.ResumeThread(info.hThread)
    kernel.CloseHandle(info.hThread)

    def stream(name, flags):
        if name not in keep:
            return None
        return os.fdopen(msvcrt.open_osfhandle(keep[name], flags), "wb" if name == "stdin" else "rb", 0)

    return Process(info.hProcess, info.dwProcessId, job,
                   stream("stdin", os.O_WRONLY), stream("stdout", os.O_RDONLY), stream("stderr", os.O_RDONLY))
