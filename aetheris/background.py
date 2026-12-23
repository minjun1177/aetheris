"""Commands the model starts and does not wait for.

`run_cmd` stays connected to a command until it ends or falls quiet, which is
right for a test run and wrong for a dev server, a watcher, or a build that
takes ten minutes: the turn either sits waiting for it or the command is
reported "waiting for input" and killed when its session times out. With
`background` set the command is started here instead and the call returns at
once with a job id.

What makes a background job worth having is being told when it ends, without
anybody remembering to look. So a job that finishes is queued (`take_finished`)
and the harness passes it on at the first moment the model can use it:

* in the middle of a turn, as a note ahead of the next request
  (`llm_client.chat_turn`, beside the channel's own note);
* at the start of the next turn the person types (`app.main`);
* at an idle, empty prompt, by starting a turn of its own (`app._watch_tasks`,
  under `BACKGROUND_WAKE`) - the same way the channel answers a question that
  arrives while nobody is at the keyboard.

Each job's output is drained by a thread for as long as it runs and the newest
`BACKGROUND_OUTPUT_CHARS` of it kept, so `read_background` can show it at any
point. Its stdin is closed at the start: nobody is there to answer a prompt,
and a program that asks one gets end-of-file instead of hanging for ever.

Stdlib only, like `shell_session`, whose `Session` this reuses.
"""

import atexit
import contextlib
import contextvars
import itertools
import threading
import time

from aetheris import shell_session

_counter = itertools.count(1)
_jobs: "dict[str, Job]" = {}
_lock = threading.Lock()


def _cfg(name):
    from aetheris import config
    return getattr(config, name)


class Job:
    """One command running with nobody waiting on it."""

    def __init__(self, command: str, session, earlier: str = ""):
        self.id = f"b{next(_counter)}"
        self.command = command
        self.session = session
        self.started = time.time()
        self.ended_at = 0.0
        self.code = None            # the exit status, once it has one
        self.stopped = False        # ended by `stop`, not on its own
        self.reported = False       # the model has been told it ended
        self._text = earlier        # what it printed before it was a job
        self._dropped = 0           # characters let go of off the front
        self._read_to = 0           # how much `read_background` has handed over
        self._done = threading.Event()
        threading.Thread(target=self._collect, name=f"background-{self.id}",
                         daemon=True).start()

    def _collect(self) -> None:
        limit = max(1000, int(_cfg("BACKGROUND_OUTPUT_CHARS")))
        closed = False
        dead_quiet_since = None
        while True:
            text, closed = self.session.drain(0.5 if not closed else 0.1)
            if text:
                with _lock:
                    self._text += text
                    if len(self._text) > limit:
                        cut = len(self._text) - limit
                        self._text = self._text[cut:]
                        self._dropped += cut
            if self.session.alive:
                dead_quiet_since = None
                continue
            if closed:
                break
            # The shell has exited and the pipes are still open. Either the
            # pumps have not caught up with its last words yet - a command that
            # ends at once exits before its output is queued - or something it
            # started holds them. Quiet for a second after the exit settles it.
            if text or dead_quiet_since is None:
                dead_quiet_since = time.time()
            elif time.time() - dead_quiet_since >= 1.0:
                break
        try:
            self.code = self.session.process.wait(timeout=3)
        except Exception:
            self.code = None
        self.ended_at = time.time()
        self._done.set()

    # -- what it has said -------------------------------------------------

    @property
    def running(self) -> bool:
        return not self._done.is_set()

    @property
    def seconds(self) -> float:
        return (self.ended_at or time.time()) - self.started

    def output(self, tail: int = 0) -> str:
        """Everything kept, or its last `tail` characters."""
        with _lock:
            text = self._text
            dropped = self._dropped
        if tail and len(text) > tail:
            return "...[earlier output trimmed]\n" + text[-tail:]
        if dropped:
            return "...[earlier output trimmed]\n" + text
        return text

    def unread(self, tail: int) -> str:
        """What arrived since the last call, at most its last `tail` characters."""
        with _lock:
            start = max(0, self._read_to - self._dropped)
            fresh = self._text[start:]
            self._read_to = self._dropped + len(self._text)
        if len(fresh) > tail:
            return "...[earlier output trimmed]\n" + fresh[-tail:]
        return fresh

    def state(self) -> str:
        if self.running:
            return f"running for {_took(self.seconds)}"
        if self.stopped:
            return f"stopped after {_took(self.seconds)}"
        if self.code:
            return f"failed (exit code {self.code}) after {_took(self.seconds)}"
        return f"finished (exit code {self.code if self.code is not None else '?'}) after {_took(self.seconds)}"

    def wait(self, timeout: float = None) -> bool:
        return self._done.wait(timeout)

    def kill(self) -> None:
        shell_session.kill_process_tree(self.session.process)


class AgentJob(Job):
    """A sub-agent working while the conversation goes on (`spawn_agent` with
    `background`). The same face as a command's job - an id, a state, an end
    the model is told about - so `/tasks`, `read_background` and `end_process`
    serve both. Its output is its report, once it has one.
    """

    def __init__(self, label: str):
        self.id = f"b{next(_counter)}"
        self.command = label
        self.started = time.time()
        self.ended_at = 0.0
        self.code = None
        self.stopped = False
        self.reported = False
        self._text = ""
        self._dropped = 0
        self._read_to = 0
        self._done = threading.Event()
        self.cancel = threading.Event()     # the sub-agent stops at its next turn

    def finish(self, report: str, failed: bool = False) -> None:
        with _lock:
            self._text = report
        self.code = 1 if failed else 0
        self.ended_at = time.time()
        self._done.set()

    def kill(self) -> None:
        self.cancel.set()
        shell_session.close_owned(self.cancel)      # the command it is waiting for


def adopt(job: "Job") -> "Job":
    """Track a job started elsewhere. Raises RuntimeError when full."""
    limit = max(1, int(_cfg("BACKGROUND_MAX_JOBS")))
    if len(running()) >= limit:
        raise RuntimeError(f"{limit} background jobs are already running")
    _jobs[job.id] = job
    return job


def _took(seconds: float) -> str:
    seconds = int(seconds)
    if seconds < 60:
        return f"{seconds}s"
    if seconds < 3600:
        return f"{seconds // 60}m{seconds % 60:02d}s"
    return f"{seconds // 3600}h{seconds % 3600 // 60:02d}m"


# ---------------------------------------------------------------------------
# the jobs
# ---------------------------------------------------------------------------

# Set by Ctrl+B while a call waits (`waiting`): move it to the background now.
MOVE = threading.Event()


# Set while a call runs whose output must not be kept anywhere the model can
# read it later - a `SECRET_USE=blind` call: it runs here, to the end.
PINNED = contextvars.ContextVar("pinned", default=False)


def movable() -> bool:
    """Whether a call made here may move to the background: only the main
    conversation's, on the main thread - not a sub-agent's, nor a turn nobody
    is watching, which has nobody to carry on the conversation with."""
    return (threading.current_thread() is threading.main_thread()
            and not _cfg("SUBAGENT_DEPTH") and not _cfg("UNATTENDED") and not PINNED.get())


def room() -> bool:
    """Whether one more job may run."""
    return len(running()) < max(1, int(_cfg("BACKGROUND_MAX_JOBS")))


def moved_text(tool: str, job_id: str, by_key: bool, seconds: int) -> str:
    """What the model is told in place of a call's result once it has moved."""
    how = "by the user" if by_key else f"after {seconds}s"
    return (f"[Background] '{tool}' is still running and was moved to the background as "
            f"job {job_id} ({how}). Its result arrives when it ends. read_background "
            f"{job_id} shows progress; end_process {job_id} stops it. Go on with other "
            f"work, or end your turn.")


@contextlib.contextmanager
def waiting():
    """While a call that may move is waited on: no key pressed yet, and
    Ctrl+B read (`tui.watch_move_key`). With no room for another job the key
    says so, once, and the call stays."""
    from aetheris import tui
    from aetheris.config import S
    MOVE.clear()
    told = []

    def pressed() -> None:
        if room():
            MOVE.set()
        elif not told:
            told.append(True)
            print(f"\r\033[K  {S.WARN}↷ {_cfg('BACKGROUND_MAX_JOBS')} background jobs are "
                  f"running - this one stays{S.R}")
    stop = tui.watch_move_key(pressed)
    try:
        yield
    finally:
        stop()


def run_or_move(tool: str, label: str, work, limit: "float | None") -> str:
    """Run `work(cancel)` - the slow part of a tool, already approved - and
    return its result; or, when it is still running after
    `AUTO_BACKGROUND_SECONDS` or Ctrl+B was pressed (`MOVE`), hand it to a job
    and return `moved_text` instead. `limit` is the call's own time limit while
    it is waited on: past it `cancel` is set and the call is a time-out. None
    is no limit of its own.

    The result is delivered once, whichever way: the worker and the waiter
    decide under one lock whether it is the tool result or the job's end.
    """
    from aetheris import config
    cancel = threading.Event()
    finished = threading.Event()
    hand = threading.Lock()
    state = {"result": None, "job": None}

    def deliver(text: str) -> None:
        with hand:
            job = state["job"]
            if job is None:
                state["result"] = text
                finished.set()
                return
            if not job.running:
                return          # stopped already: what it says now is dropped
            job.finish(text, failed=text.startswith(config.TOOL_ERROR_PREFIX))

    def work_on() -> None:
        try:
            text = work(cancel)
        except BaseException as error:      # a thread has nobody to raise to
            text = f"{config.TOOL_ERROR_PREFIX} '{tool}' failed: {error}"
        deliver(str(text))

    threading.Thread(target=contextvars.copy_context().run, args=(work_on,),
                     name=f"call-{tool}", daemon=True).start()
    timed_out = (f"{config.TOOL_ERROR_PREFIX} '{tool}' timed out after {limit:g}s."
                 if limit is not None else "")
    try:
        if not movable():
            if finished.wait(limit):
                return state["result"]
            cancel.set()
            return timed_out
        with waiting():
            return _wait_or_move(tool, label, limit, cancel, finished, hand, state, timed_out)
    except BaseException:
        cancel.set()        # Ctrl+C: nobody is waiting for it any more
        raise


def _letting_go(job, cancel, hand):
    """`kill` for a moved call: asked to stop, and let go of at once. Not every
    call can be interrupted where it is - a request already sent goes on - so
    the job ends now and whatever the call returns later is dropped."""
    def kill() -> None:
        cancel.set()
        with hand:
            if job.running:
                job.finish("Stopped. The call may still finish on the other side; its "
                           "result is dropped, not waited for.")
    return kill


def _wait_or_move(tool, label, limit, cancel, finished, hand, state, timed_out) -> str:
    auto = float(_cfg("AUTO_BACKGROUND_SECONDS") or 0)
    began = time.time()
    while not finished.wait(0.05):
        elapsed = time.time() - began
        by_key = MOVE.is_set()
        if (by_key or (auto > 0 and elapsed >= auto)) and room():
            with hand:
                if finished.is_set():
                    break
                job = AgentJob(label)
                job.cancel = cancel
                job.kill = _letting_go(job, cancel, hand)
                try:
                    adopt(job)
                except RuntimeError:
                    job = None
                if job is not None:
                    state["job"] = job
                    return moved_text(tool, job.id, by_key, int(auto))
        MOVE.clear()
        if limit is not None and elapsed >= limit:
            cancel.set()
            return timed_out
    return state["result"]


def running() -> "list[Job]":
    return [job for job in _jobs.values() if job.running]


def jobs() -> "list[Job]":
    """Every job this session started, oldest first."""
    return sorted(_jobs.values(), key=lambda job: job.started)


def get(job_id: str) -> "Job | None":
    return _jobs.get(str(job_id or "").strip())


def start(command: str, env: dict | None = None, confined: bool = True) -> Job:
    """Start `command` in the background. Raises OSError, or RuntimeError when full."""
    limit = max(1, int(_cfg("BACKGROUND_MAX_JOBS")))
    if len(running()) >= limit:
        raise RuntimeError(f"{limit} background commands are already running")
    session = shell_session.start(command, env=env, confined=confined)
    try:
        if session.process.stdin is not None:
            session.process.stdin.close()
    except Exception:
        pass
    job = Job(command, session)
    _jobs[job.id] = job
    return job


def hand_over(command: str, session, earlier: str) -> Job:
    """A command already running in the foreground, made a job as it is: the
    output so far kept, the rest collected from here on, and its stdin closed,
    as a job started in the background has it. Raises RuntimeError when full."""
    try:
        if session.process.stdin is not None:
            session.process.stdin.close()
    except Exception:
        pass
    shell_session._sessions.pop(session.id, None)     # no longer send_input's
    return adopt(Job(command, session, earlier))


def stop(job_id: str) -> "Job | None":
    """End a job and everything it started. None if there is no such job."""
    job = get(job_id)
    if job is None:
        return None
    if job.running:
        job.stopped = True
        job.reported = True         # stopped on purpose: nothing to be told about
        job.kill()
        job.wait(5)
    return job


def take_finished() -> "list[Job]":
    """The jobs that have ended since the model was last told. Each is handed out once."""
    finished = []
    for job in jobs():
        if not job.running and not job.reported:
            job.reported = True
            finished.append(job)
    return finished


def describe(job: Job, tail: int = 2000) -> str:
    """One finished job, as the model is told about it."""
    output = job.output(tail).rstrip()
    head = (f"[Background] Job {job.id} (`{job.command}`) {job.state()}.")
    if output:
        return f"{head} The end of its output:\n{output}"
    return f"{head} It printed nothing."


def note(jobs_ended: list) -> str:
    """The message that passes ended jobs on, or "" for none.

    Redacted here, not by the caller: this reaches the model as a message of
    its own, not as a tool result, so the redaction `tools._dispatch` gives
    `run_cmd` and `read_background` never sees it.
    """
    if not jobs_ended:
        return ""
    from aetheris import vault
    parts = [describe(job) for job in jobs_ended]
    parts.append("Read more of a job's output with read_background if you need it.")
    return vault.redact("\n\n".join(parts))


def shutdown() -> None:
    for job in list(_jobs.values()):
        if job.running:
            job.stopped = True
            job.kill()


atexit.register(shutdown)
