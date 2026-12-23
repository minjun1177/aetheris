"""An OS sandbox for what the model runs: `run_cmd`, `run_python` and auto-verify.

Reads are allowed everywhere. Writes are allowed in the project, in every
`/add-dir` directory and in a scratch directory made for the session, which
also stands in for the OS temp dir. Everything else is read-only. On Linux and
macOS the network is blocked as well; Windows has no cheap way to do that, so
there it is not, and `/doctor` says so.

* Linux: bubblewrap (`bwrap`), a read-only bind of `/` with the writable
  directories bound over it.
* macOS: `sandbox-exec` with a generated SBPL profile.
* Windows: a low-integrity token (`winsandbox.py`, ctypes), with the writable
  directories given a low mandatory label for as long as the sandbox is used.

The one rule that matters: with `SANDBOX` on and the tool missing, the command
is refused (`Unavailable`). It is never run bare - a sandbox that quietly
turns itself off is worse than none, because the person believes in it.

Stdlib only. The pure builders (`linux_argv`, `sbpl_profile`, `mac_argv`) take
everything as arguments so they can be checked on any OS.
"""

import atexit
import glob
import os
import re
import select
import shutil
import subprocess
import sys
import tempfile

from aetheris import config

PLATFORM = sys.platform          # a module variable so tests can ask about the others

INSTALL_HINT = {
    "linux": ("bubblewrap (bwrap) is not installed: install it (apt install "
              "bubblewrap, dnf install bubblewrap or pacman -S bubblewrap)"),
    "darwin": "sandbox-exec was not found; it ships with macOS in /usr/bin",
}


class Unavailable(OSError):
    """The sandbox is on and cannot be had. An OSError so a caller that starts
    a command and already handles that never mistakes it for 'too many jobs'."""


# -- what a sandboxed command may write ------------------------------------

_scratch = ""


def scratch() -> str:
    """The session's scratch directory, made on first use and removed at exit."""
    global _scratch
    if not _scratch or not os.path.isdir(_scratch):
        _scratch = os.path.realpath(tempfile.mkdtemp(prefix="aetheris-sandbox-"))
        atexit.register(shutil.rmtree, _scratch, ignore_errors=True)
    return _scratch


def writable_dirs(extra=()) -> list:
    """The project, the `/add-dir` directories and `extra`, resolved and distinct."""
    found = []
    candidates = [os.getcwd(), *[d for d in config.ADDED_DIRS if isinstance(d, str)], *extra]
    for directory in candidates:
        try:
            real = os.path.realpath(directory)
        except (OSError, ValueError):
            continue
        if os.path.isdir(real) and real not in found:
            found.append(real)
    return found


# -- the three builders ------------------------------------------------------

def protected_paths(writable) -> list:
    """`(kind, path)` for the git control files inside the writable dirs.

    The harness's own git runs outside the sandbox - auto-commit, `git_status`,
    the status line - and runs what a repository's hooks name and obeys what
    its config says (`core.fsmonitor`, filter and diff drivers). Writable, they
    would be a way out of the sandbox. `"ro"` paths are kept read-only; a
    `"pin"` is a `.git` dir that may be written in but not removed or renamed,
    or a fresh `.git` with a config of its own could take its place. A
    worktree's `commondir` names where its config lives, so it is `"ro"`; a
    top-level `.git` has none, and `git_ops` refuses one that has.
    A repository further down, a submodule among them, keeps a config the sandbox
    can write; `git_ops.refusal` keeps the harness's git out of those instead.
    """
    found = []
    for directory in writable:
        dot = os.path.join(directory, ".git")
        if os.path.isfile(dot):                 # a linked worktree's pointer
            found.append(("ro", dot))
            continue
        if not os.path.isdir(dot):
            continue
        found.append(("pin", dot))
        try:
            # Made if missing, so there is something to keep read-only: a hooks
            # dir the sandbox could create is a hook your own `git commit` runs,
            # and a config.worktree is read once `git sparse-checkout` turns it on.
            os.makedirs(os.path.join(dot, "hooks"), exist_ok=True)
            for name in ("config", "config.worktree"):
                if not os.path.exists(os.path.join(dot, name)):
                    open(os.path.join(dot, name), "a").close()
        except OSError:
            pass
        found += [("ro", os.path.join(dot, name)) for name in ("config", "config.worktree", "hooks")
                  if os.path.exists(os.path.join(dot, name))]
        found += [("ro", path) for path in sorted(glob.glob(os.path.join(dot, "worktrees", "*", "commondir")))]
    return found


# -- local sockets ----------------------------------------------------------
#
# A unix socket is not the network: `--unshare-net` and `(deny network*)` stop
# TCP, but connecting to a socket file is allowed by a read-only bind. Through
# the Docker socket a command is root on the host; through the SSH or GPG agent
# it signs as you. So the socket files that are there are masked one by one.

_SOCKET_DIRS = ("/run", "/var/run", "/private/var/run")
_SOCKET_LIMIT = 5000           # entries looked at under each of those


def _is_socket(path: str) -> bool:
    import stat
    try:
        return stat.S_ISSOCK(os.stat(path).st_mode)
    except OSError:
        return False


def local_sockets(writable=()) -> list:
    """The socket files a sandboxed command could connect to, outside `writable`.

    The system's run directories, the agent and Docker sockets the environment
    names, and the usual ones in the home. A socket made later is not here:
    shortcut: it is checked when a command is wrapped, not while it runs.
    """
    found = []
    for top in _SOCKET_DIRS:
        if not os.path.isdir(top) or os.path.islink(top):
            continue
        looked = 0
        for here, dirs, files in os.walk(top):
            looked += len(files) + len(dirs)
            found += [os.path.join(here, name) for name in files]
            if looked > _SOCKET_LIMIT:
                break
    home = os.path.expanduser("~")
    named = [os.environ.get("SSH_AUTH_SOCK", ""),
             os.environ.get("DOCKER_HOST", "").removeprefix("unix://")]
    for pattern in (".docker/**/*.sock", ".docker/*.sock", ".colima/**/*.sock",
                    ".orbstack/**/*.sock", ".gnupg/S.*", ".rd/*.sock"):
        named += glob.glob(os.path.join(home, pattern), recursive=True)
    found += [path for path in named if path]
    inside = [os.path.realpath(d) for d in writable]
    sockets = []
    for path in found:
        real = os.path.realpath(path)
        if real in sockets or not _is_socket(real):
            continue
        if any(os.path.commonpath([real, d]) == d for d in inside if os.path.isabs(d)):
            continue                    # the project's own: a dev server it runs
        if PLATFORM.startswith("linux") and os.path.commonpath([real, "/tmp"]) == "/tmp":
            continue                    # /tmp is the scratch dir in there: not reachable
        sockets.append(real)
    return sockets


def linux_argv(command, writable, scratch_dir: str, network: bool, protected=()) -> list:
    """`bwrap` around `command`: a string goes through `/bin/sh -c`, a list as it is.

    /tmp comes first so that a project that lives under it is bound over the
    scratch dir rather than hidden by it; `protected` comes after the writable
    dirs, so it is read-only inside them.
    """
    argv = ["bwrap", "--ro-bind", "/", "/", "--dev", "/dev", "--proc", "/proc",
            "--bind", scratch_dir, "/tmp"]
    for directory in writable:
        argv += ["--bind", directory, directory]
    for kind, path in protected:
        if kind == "mask":              # a socket: /dev/null over it, nothing to connect to
            argv += ["--ro-bind", "/dev/null", path]
            continue
        # Bound onto itself, a dir is a mount point: it stays writable, and
        # cannot be renamed or removed.
        argv += ["--bind" if kind == "pin" else "--ro-bind", path, path]
    if not network:
        argv.append("--unshare-net")
    argv += ["--unshare-pid", "--die-with-parent", "--new-session", "--"]
    return argv + (["/bin/sh", "-c", command] if isinstance(command, str) else list(command))


def _quoted(path: str) -> str:
    return '"' + path.replace("\\", "\\\\").replace('"', '\\"') + '"'


def sbpl_profile(writable, scratch_dir: str, network: bool, protected=()) -> str:
    """The Seatbelt profile: allow everything, then take writing back.

    The later rule wins, so `protected` is denied after the writable dirs."""
    allowed = " ".join(f"(subpath {_quoted(d)})" for d in [*writable, scratch_dir])
    profile = ("(version 1)(allow default)(deny file-write*)"
               f"(allow file-write* {allowed} (literal \"/dev/null\") "
               "(subpath \"/dev/fd\") (regex #\"^/dev/tty\"))")
    read_only = [p for kind, p in protected if kind == "ro"]
    if read_only:
        profile += "(deny file-write* " + " ".join(f"(subpath {_quoted(p)})" for p in read_only) + ")"
    for kind, path in protected:
        if kind == "pin":
            profile += f"(deny file-write-unlink (literal {_quoted(path)}))"
    if not network:
        profile += "(deny network*)(allow network* (remote unix-socket))(allow network* (local unix-socket))"
    masked = [p for kind, p in protected if kind == "mask"]
    if masked:
        # After the allow, so it wins: these sockets stay shut either way.
        profile += "(deny network-outbound " + " ".join(f"(literal {_quoted(p)})" for p in masked) + ")"
    return profile


def mac_argv(command, writable, scratch_dir: str, network: bool, protected=()) -> list:
    argv = ["sandbox-exec", "-p", sbpl_profile(writable, scratch_dir, network, protected)]
    return argv + (["/bin/sh", "-c", command] if isinstance(command, str) else list(command))


# -- is there a sandbox here -------------------------------------------------

_probed: dict = {}


def _bwrap_works(path: str) -> str:
    """"" if bwrap can make a sandbox here, else why not. Asked once per path.

    Installed is not enough: a kernel or a container with user namespaces
    switched off has the binary and cannot use it. The probe takes the same
    flags a real call does (--proc, --unshare-pid, --unshare-net ...), as a
    container can allow some of them and not others.
    """
    if path not in _probed:
        try:
            done = subprocess.run([path, *linux_argv(["true"], [], "/tmp", network=False)[1:]], capture_output=True,
                                  text=True, timeout=10, stdin=subprocess.DEVNULL)
            lines = (done.stderr or "").strip().splitlines()
            _probed[path] = "" if done.returncode == 0 else (lines[-1] if lines else "it exited with an error")
        except (OSError, subprocess.SubprocessError) as error:
            _probed[path] = str(error)
    return _probed[path]


def available() -> tuple:
    """(True, "") when this OS's tool is here and works, else (False, what to do)."""
    if PLATFORM.startswith("linux"):
        path = shutil.which("bwrap")
        if not path:
            return False, INSTALL_HINT["linux"]
        why = _bwrap_works(path)
        if why:
            return False, (f"bwrap is installed but cannot make a sandbox here ({why}); "
                           "user namespaces may be disabled")
        return True, ""
    if PLATFORM == "darwin":
        if shutil.which("sandbox-exec"):
            return True, ""
        return False, INSTALL_HINT["darwin"]
    if PLATFORM == "win32":
        return True, ""
    return False, f"there is no sandbox for {PLATFORM}"


def enabled() -> bool:
    return bool(config.SANDBOX)


def wrap(command, writable=None) -> tuple:
    """(what to run, extra settings) for `command`.

    Off: the command unchanged and nothing extra. On: the tool's command line
    and `{"shell": False, "env_add": {...}}`, or on Windows `{"low_integrity": True}`.
    Raises `Unavailable` when it is on and cannot be had - never an unwrapped command.
    """
    if not enabled():
        return command, {}
    ok, hint = available()
    if not ok:
        raise Unavailable(f"the sandbox is on but not available: {hint}. The command was not run. "
                          "Turn the sandbox off with /set SANDBOX off to run it unconfined.")
    directories = writable_dirs(writable or ())
    place = scratch()
    protected = protected_paths(directories)
    from aetheris import git_ops
    git_ops.expose(directories)         # before the command can add a .git of its own
    # Last, and looked at once more: bwrap cannot mask a socket whose owner has
    # removed it since, and would run nothing. (One that goes after this: `popen`.)
    protected += [("mask", path) for path in local_sockets(directories + [place]) if os.path.exists(path)]
    if PLATFORM == "win32":
        return command, {"low_integrity": True, "writable": directories + [place],
                         # a pin is left out: a Medium .git would take git's own writes there away
                         "protected": [p for kind, p in protected if kind == "ro"], "env_add": {"TEMP": place, "TMP": place}}
    if PLATFORM == "darwin":
        argv = mac_argv(command, directories, place, bool(config.SANDBOX_NETWORK), protected)
        return argv, {"shell": False, "env_add": {"TMPDIR": place}}
    return (linux_argv(command, directories, place, bool(config.SANDBOX_NETWORK), protected),
            {"shell": False, "env_add": {"TMPDIR": "/tmp"}})


def _start(argv, env, kwargs) -> tuple:
    """(process, whether its command was reached) for a `bwrap` command line.

    bwrap mounts after it has started, and when a mount fails it ends without
    running anything. What it runs therefore says so first, down a pipe; one that
    closes with nothing said is a command that never ran, and may be started again.
    (The pipe stays open in the command: `sh` cannot close a number above 9.)
    """
    shell = ["/bin/sh"]
    if os.path.exists("/bin/bash") and not all(re.fullmatch("[A-Za-z_][A-Za-z0-9_]*", name) for name in env):
        # dash drops a variable whose name it could not have made, such as `a.b`.
        shell = ["/bin/bash", "--norc", "-p"]       # with nothing of the person's own setup
    at = argv.index("--") + 1
    heard, say = os.pipe()
    process = None
    try:
        try:
            process = subprocess.Popen(
                [*argv[:at], *shell, "-c", f'echo >/proc/self/fd/{say}; exec "$@"', "sh", *argv[at:]],
                shell=False, env=env, pass_fds=(say,), **kwargs)
        finally:
            os.close(say)
        waiting = select.poll()
        waiting.register(heard, select.POLLIN)
        return process, not waiting.poll(10_000) or bool(os.read(heard, 1))
    except BaseException:               # Ctrl+C: nobody else knows of it yet
        if process is not None:
            process.kill()
            process.wait()
        raise
    finally:
        os.close(heard)


def popen(command, writable=None, env=None, **kwargs):
    """`subprocess.Popen`, confined when `SANDBOX` is on. `command` is a string
    (run by the shell) or a list. Raises `Unavailable` rather than run bare."""
    wrapped, extra = wrap(command, writable)
    if not extra:
        return subprocess.Popen(command, shell=isinstance(command, str), env=env, **kwargs)
    merged = dict(os.environ if env is None else env)
    merged.update(extra["env_add"])
    if extra.get("low_integrity"):
        from aetheris import winsandbox
        return winsandbox.popen(command, extra["writable"], merged,
                                protected=extra.get("protected", ()), **kwargs)
    if not PLATFORM.startswith("linux"):
        return subprocess.Popen(wrapped, shell=False, env=merged, **kwargs)
    process, reached = _start(wrapped, merged, kwargs)
    for _ in range(2):
        if reached:
            break
        # A socket went between `wrap` looking and bwrap mounting over it, most likely.
        process.communicate()
        process, reached = _start(wrap(command, writable)[0], merged, kwargs)
    return process


def run(command, writable=None, *, capture_output=False, text=False, encoding=None,
        errors=None, timeout=None, input=None, **kwargs):
    """`subprocess.run`, confined when `SANDBOX` is on. Same timeout rule: the
    child is killed and `TimeoutExpired` raised."""
    if not enabled():
        return subprocess.run(command, shell=isinstance(command, str), capture_output=capture_output,
                              text=text, encoding=encoding, errors=errors, timeout=timeout,
                              input=input, **kwargs)
    if capture_output:
        kwargs.update(stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if input is not None:
        kwargs["stdin"] = subprocess.PIPE
    process = popen(command, writable, **kwargs)
    try:
        out, err = process.communicate(input.encode(encoding or "utf-8") if isinstance(input, str) else input,
                                       timeout=timeout)
    except subprocess.TimeoutExpired:
        process.kill()
        process.communicate()
        raise
    if text or encoding or errors:
        out = out.decode(encoding or "utf-8", errors or "strict") if out is not None else None
        err = err.decode(encoding or "utf-8", errors or "strict") if err is not None else None
    return subprocess.CompletedProcess(command, process.returncode, out, err)


# -- when a command fails, was it the sandbox ---------------------------------

_SIGNS = ("read-only file system", "permission denied", "operation not permitted",
          "network is unreachable", "could not resolve host", "name or service not known",
          "temporary failure in name resolution", "errno 30", "errno 13", "errno 101",
          "access is denied", "winerror 5", "connection refused", "no route to host")

HINT = ("[Sandbox] This may be the sandbox: commands here can write only in the project and "
        "cannot reach the network. If it really has to write elsewhere or go online, call "
        "run_cmd again with \"sandbox\": false - the user is asked first.")


def failure_hint(output: str) -> str:
    """The note to add to a failed sandboxed command's output, or "" if it does not look like it."""
    lowered = (output or "").lower()
    return HINT if any(sign in lowered for sign in _SIGNS) else ""


def release() -> None:
    """Undo what the sandbox did to the machine: the Windows labels. A no-op elsewhere."""
    if PLATFORM == "win32":
        from aetheris import winsandbox
        winsandbox.restore_all()


if PLATFORM == "win32":
    atexit.register(release)
