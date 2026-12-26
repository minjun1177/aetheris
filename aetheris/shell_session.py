"""Live shell sessions: run a command, and talk to it while it is still running.

A captured `subprocess.run` can only ever report what a command printed after it
finished, which is no use for anything that asks a question. Here the process is
kept alive instead: its output is drained continuously, and the moment it goes
quiet - which is what a program waiting at a prompt looks like from outside - the
output so far is handed to the model, which replies with the next line.

Deciding *when* it has gone quiet for good is the whole difficulty: silence
alone cannot tell a program waiting at a prompt from one that is busy. What is
available differs by platform, so the best signal each one offers is used - see
`read_until_idle`. None of them is certain, so the model is told the program is
*probably* waiting, and can send an empty input to keep listening instead.

Stdlib only, so this stays importable from anywhere in the harness.
"""

import atexit
import contextvars
import itertools
import os
import queue
import signal
import subprocess
import sys
import threading
import time


# Linux answers "is this parked in read() on fd 0" exactly; nowhere else does.
PROC_READABLE = os.path.isdir("/proc") and os.path.exists("/proc/self/syscall")

_counter = itertools.count(1)
_sessions: "dict[str, Session]" = {}
_live: set = set()              # every command started here and not seen to end: see `shutdown`
# Whose commands these are: a sub-agent's, so that stopping it stops them.
OWNER = contextvars.ContextVar("aetheris_command_owner", default=None)


def _cfg(name):
    from aetheris import config
    return getattr(config, name)


def _fallback_encodings() -> list:
    """What the console might be speaking when it is not UTF-8, best first."""
    try:
        from aetheris import config
        return [enc for enc in config._console_encodings()
                if enc.lower().replace("-", "") != "utf8"]
    except Exception:
        try:
            import locale
            preferred = locale.getpreferredencoding(False)
            return [preferred] if preferred else []
        except Exception:
            return []


def _default_child_encoding() -> str:
    """What to encode input as before the child's output has told us better."""
    if os.name == "nt":
        candidates = _fallback_encodings()
        if candidates:
            return candidates[0]
    return "utf-8"


def _decode_ready(buffer: bytes, encoding: str) -> tuple:
    """Decode the complete part of `buffer`. Returns (text, leftover, decoded).

    A multi-byte character split across two reads is kept back rather than
    mangled; anything else that will not decode means the encoding is wrong.
    """
    try:
        return buffer.decode(encoding), b"", True
    except UnicodeDecodeError as error:
        if error.reason == "unexpected end of data" and error.end == len(buffer):
            return buffer[:error.start].decode(encoding, "replace"), buffer[error.start:], True
        return "", buffer, False


def kill_process_tree(process) -> None:
    """Kill the command and everything it started, not just the shell in front."""
    try:
        if os.name == "nt":
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(process.pid)],
                           capture_output=True, check=False)
        else:
            try:
                group = os.getpgid(process.pid)
            except ProcessLookupError:
                # macOS has no group for one that ended and was not waited for,
                # while its children live on in it. Waited for, the number may
                # be somebody else's by now.
                if process.returncode is not None:
                    raise
                group = process.pid
            os.killpg(group, signal.SIGKILL)
    except Exception:
        try:
            process.kill()
        except Exception:
            pass


class Session:
    """One running command, with its output drained by background threads."""

    def __init__(self, command: str, process):
        self.id = f"s{next(_counter)}"
        self.command = command
        self.process = process
        self.confined = False       # started inside the sandbox (`start`)
        self.owner = OWNER.get()
        self.started = time.time()
        self.encoding = _default_child_encoding()
        self._encoding_settled = False
        self._queue: queue.Queue = queue.Queue()
        self._open_pipes = 0
        self._closed = 0          # pipes `drain` has seen close; `read_until_idle` counts its own

        for stream in (process.stdout, process.stderr):
            if stream is None:
                continue
            self._open_pipes += 1
            threading.Thread(target=self._pump, args=(stream,), daemon=True).start()

    # -- reading ----------------------------------------------------------

    def _pump(self, stream) -> None:
        """Forward bytes the moment they arrive, not line by line.

        A prompt like `guess: ` has no newline, so anything that waits for one
        would never see the question the program is asking.

        UTF-8 is tried first because it is the only one of the candidates that
        can say it is wrong: almost any byte is legal cp949, so guessing that
        first would silently turn good text into mojibake. If the bytes turn out
        not to be UTF-8 - a Python older than 3.15 printing to a pipe on Korean
        Windows, say - the code page takes over from there, for what this
        program sends *and* for what we send back to it.

        The pump closes its own end of the pipe, and nothing else may. On
        Windows `os.read` holds the C runtime's lock on the descriptor for as
        long as it waits, and closing that descriptor waits for the same lock -
        so a `close()` from another thread blocks until something is printed.
        A program the command left running in the background (`start /b`)
        holds the pipe open and may never print again, and the thread that
        closed would be the main one, which every tool call is waiting on.
        """
        fd = stream.fileno()
        buffer = b""
        encoding = "utf-8"
        downgraded = False

        try:
            while True:
                data = os.read(fd, 65536)
                if not data:
                    break
                buffer += data

                text, buffer, decoded = _decode_ready(buffer, encoding)
                if not decoded and not downgraded:
                    encoding = self._choose_encoding()
                    downgraded = True
                    text, buffer, _ = _decode_ready(buffer, encoding)
                elif not decoded:
                    text, buffer = buffer.decode(encoding, "replace"), b""

                if text:
                    if not downgraded and not self._encoding_settled and not text.isascii():
                        # It really is UTF-8, so answer it in UTF-8 too.
                        self.encoding = "utf-8"
                        self._encoding_settled = True
                    self._queue.put(text)
        except Exception:
            pass
        finally:
            if buffer:
                self._queue.put(buffer.decode(encoding, "replace"))
            self._queue.put(None)
            try:
                stream.close()
            except Exception:
                pass

    def _choose_encoding(self) -> str:
        """The child is not speaking UTF-8; fall back to the console's code page."""
        candidates = _fallback_encodings()
        chosen = candidates[0] if candidates else "utf-8"
        self.encoding = chosen
        self._encoding_settled = True
        return chosen

    def cpu_seconds(self) -> float | None:
        """CPU burned by the whole tree so far, or None if it cannot be read.

        Where /proc is not available this is the only thing left to go on. It
        separates a program that is computing from one that is idle - but not an
        idle one that is waiting for input from an idle one that is sleeping,
        which is why it only shortens the wait instead of ending it.
        """
        try:
            import psutil
        except ImportError:
            return None
        try:
            parent = psutil.Process(self.process.pid)
            processes = [parent] + parent.children(recursive=True)
        except Exception:
            return None

        total = 0.0
        seen = False
        for proc in processes:
            try:
                times = proc.cpu_times()
                total += times.user + times.system
                seen = True
            except Exception:
                continue
        return total if seen else None

    def blocked_on_stdin(self) -> bool:
        """Is anything in this process tree parked in read() on fd 0?

        Only /proc can answer this outright, and when it can it is trusted both
        ways - a "no" is as informative as a "yes".
        """
        if not PROC_READABLE:
            return False
        for pid in self._descendants():
            try:
                with open(f"/proc/{pid}/syscall", encoding="ascii") as f:
                    fields = f.read().split()
            except Exception:
                continue
            # "<syscall number> <arg0> ..."; read() is 0 on x86-64, 63 on arm64,
            # and its first argument is the file descriptor.
            if len(fields) >= 2 and fields[0] in ("0", "63"):
                try:
                    if int(fields[1], 16) == 0:
                        return True
                except ValueError:
                    continue
        return False

    def _descendants(self) -> list:
        """The shell plus whatever it started - the program itself is a child."""
        pids, seen, i = [self.process.pid], set(), 0
        while i < len(pids) and len(pids) < 32:
            pid = pids[i]
            i += 1
            if pid in seen:
                continue
            seen.add(pid)
            try:
                for task in os.listdir(f"/proc/{pid}/task"):
                    with open(f"/proc/{pid}/task/{task}/children", encoding="ascii") as f:
                        pids.extend(int(child) for child in f.read().split())
            except Exception:
                pass
        return pids

    def read_until_idle(self, idle: float, deadline: float,
                        patience: float = None, stop=None) -> tuple[str, bool, bool]:
        """Collect output until the command is waiting, ends, or time runs out.

        Going quiet is not enough on its own - a program that is merely busy
        looks the same. Three things separate them, best first:

        * a prompt is normally left unterminated (`추측: ` has no newline);
        * on Linux, /proc says outright whether a thread is parked in read() on
          fd 0, and is trusted in both directions;
        * everywhere else - Windows above all - CPU time is all there is. Idle
          means "not computing", which covers waiting for input but also plain
          sleeping, so it only shortens the wait rather than ending it.

        With none of them, the silence has to last `patience` seconds before it
        counts as a question.

        A shell that has exited is not asking anything, so silence after it
        has gone means the command is over - even though the pipes are still
        open, because something it started in the background inherited them
        and will hold them for as long as it runs. The silence is counted from
        when the exit was seen, not from before it: the last thing a program
        prints can still be on its way through the pump when it exits.

        `stop`, an Event, ends the wait as the deadline does once it is set.

        Returns (text, ended, timed_out).
        """
        if patience is None:
            patience = float(_cfg("CMD_WAIT_TIMEOUT"))
        idle_grace = float(_cfg("CMD_IDLE_GRACE"))
        chunks = []
        closed = 0
        quiet_since = None
        cpu_mark = None
        exited = False

        while True:
            now = time.time()
            if now >= deadline or (stop is not None and stop.is_set()):
                return "".join(chunks), False, True
            try:
                item = self._queue.get(timeout=min(idle, deadline - now))
            except queue.Empty:
                if time.time() >= deadline:
                    # The wait ended on the deadline, not on the command falling
                    # quiet: it is still talking, it just will not stop.
                    return "".join(chunks), False, True

                text = "".join(chunks)
                if not self.alive:
                    if exited:
                        return text, True, False        # only the background is left
                    exited = True                       # one more wait to drain the pumps
                    continue
                if quiet_since is None:
                    quiet_since = time.time()
                    cpu_mark = self.cpu_seconds()

                if text and not text.endswith("\n"):
                    return text, False, False           # shaped like a prompt

                limit = patience
                if PROC_READABLE:
                    if self.blocked_on_stdin():
                        return text, False, False       # /proc: parked in read(0)
                    # /proc says it is not, so there is nothing to hurry for.
                else:
                    cpu_now = self.cpu_seconds()
                    if (cpu_mark is not None and cpu_now is not None
                            and cpu_now - cpu_mark < 0.02):
                        limit = min(patience, idle_grace)

                if time.time() - quiet_since >= limit:
                    return text, False, False
                continue

            if item is None:
                closed += 1
                if closed >= self._open_pipes:
                    return "".join(chunks), True, False
                continue
            quiet_since = None
            chunks.append(item)

    def drain(self, timeout: float) -> tuple[str, bool]:
        """What arrived within `timeout` seconds. Returns (text, every_pipe_closed).

        For a command nobody is waiting on (`background.py`): it is read for as
        long as it runs, a chunk at a time, rather than until it falls quiet.
        """
        chunks = []
        try:
            item = self._queue.get(timeout=max(0.0, timeout))
        except queue.Empty:
            return "", self._closed >= self._open_pipes
        while True:
            if item is None:
                self._closed += 1
            else:
                chunks.append(item)
            try:
                item = self._queue.get_nowait()
            except queue.Empty:
                break
        return "".join(chunks), self._closed >= self._open_pipes

    # -- writing ----------------------------------------------------------

    def send(self, text: str) -> bool:
        if not text:
            return True
        if not text.endswith("\n"):
            text += "\n"        # a program blocks on a line without its newline
        try:
            payload = text.encode(self.encoding, "replace")
        except LookupError:
            payload = text.encode("utf-8", "replace")
        try:
            self.process.stdin.write(payload)
            self.process.stdin.flush()
            return True
        except Exception:
            return False

    # -- lifecycle --------------------------------------------------------

    @property
    def alive(self) -> bool:
        return self.process.poll() is None

    @property
    def age(self) -> float:
        return time.time() - self.started

    def close(self) -> int | None:
        kill_process_tree(self.process)
        # Only stdin: the pumps close stdout and stderr themselves (`_pump`).
        try:
            if self.process.stdin is not None:
                self.process.stdin.close()
        except Exception:
            pass
        _sessions.pop(self.id, None)
        _live.discard(self)
        try:
            return self.process.wait(timeout=3)
        except Exception:
            return None


# ---------------------------------------------------------------------------
# registry
# ---------------------------------------------------------------------------

def start(command: str, env: dict | None = None, confined: bool = True):
    """Launch a command with its pipes wired up. Raises OSError on failure.

    `env` None inherits this process's environment as it is. With `SANDBOX` on
    the command runs in the sandbox unless `confined` is False; with the
    sandbox's tool missing this raises `sandbox.Unavailable` instead.
    """
    from aetheris import config, sandbox
    streams = dict(stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                   start_new_session=(os.name != "nt"))
    if config.SANDBOX and confined:
        process = sandbox.popen(command, env=env, **streams)
    else:
        process = subprocess.Popen(command, shell=True, env=env, **streams)
    session = Session(command, process)
    session.confined = bool(config.SANDBOX and confined)
    for ended in [each for each in list(_live) if not each.alive]:
        _live.discard(ended)
    _live.add(session)
    return session


def register(session: Session) -> None:
    _sessions[session.id] = session
    prune()
    # At least one, whatever the setting says. `CMD_MAX_SESSIONS` is a number
    # somebody can set to nought, and nought here meant killing the command
    # that was registering - the one the model is about to send input to.
    limit = max(1, int(_cfg("CMD_MAX_SESSIONS")))
    while len(_sessions) > limit:
        oldest = min(_sessions.values(), key=lambda s: s.started)
        oldest.close()
        _sessions.pop(oldest.id, None)      # close() normally does; never loop if not


def prune() -> None:
    """Drop sessions that have exited or outstayed their welcome."""
    lifetime = float(_cfg("CMD_SESSION_LIFETIME"))
    for session in list(_sessions.values()):
        if not session.alive or session.age > lifetime:
            session.close()


def get(session_id: str) -> "Session | None":
    if not session_id:
        # One running session is unambiguous; the model often omits the id.
        return next(iter(_sessions.values())) if len(_sessions) == 1 else None
    return _sessions.get(str(session_id).strip())


def active() -> "list[Session]":
    prune()
    return list(_sessions.values())


def close_owned(owner) -> None:
    """Stop what is running for `owner`: the commands of a sub-agent given up on."""
    for session in list(_live):
        if session.owner is owner and session.alive:
            session.close()


def shutdown() -> None:
    """Stop every command still running, one being waited for as much as one
    kept to be answered: each is in a session of its own, so nothing else will."""
    global _stopping
    _stopping = True
    for session in {*_live, *_sessions.values()}:
        if session.alive:
            session.close()


atexit.register(shutdown)


exiting = False                 # told to end by a signal: a prompt in the way lets go
_stopping = False               # the commands are being stopped: a second signal waits for that


def _exit(number, _frame) -> None:
    global exiting
    if _stopping:
        return
    exiting = True
    sys.exit(128 + number)


def exit_on_signals() -> None:
    """Make a polite kill an ordinary exit, so that what is run at exit runs.

    `timeout 60 aetheris -p ...`, a cancelled CI job, a closed terminal: the
    default for each ends the process on the spot, and the command it was
    waiting for went on without it.
    """
    for name in ("SIGTERM", "SIGHUP"):
        number = getattr(signal, name, None)
        try:
            if number is not None and signal.getsignal(number) is not signal.SIG_IGN:   # `nohup`
                signal.signal(number, _exit)
        except (ValueError, OSError):
            pass
