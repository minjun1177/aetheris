"""The panel on the right: the session's title, its context use, the todo list
and the sub-agents at work - while the model works as well as at the prompt.

The program does not own the screen. What it prints goes into the terminal's
own scrollback, and only the prompt is drawn again. So the panel is drawn over
the right-hand columns by position, and kept clear of everything else:

- **The transcript stays out of it.** `config.tw` is the terminal's width less
  the panel, so everything is laid out narrower, and the recorder breaks a line
  the program did not wrap itself where the ledger does (`screen.Ledger.feed`).
- **The scrollback stays clean.** A row that scrolls off the top keeps what
  was drawn on it. So before anything that may scroll is written, the panel is
  erased, and drawn again after (`around`).
- **The prompt draws around it.** While a prompt is open prompt_toolkit owns
  the screen; it is told the narrower width, and the panel is taken off before
  each of its renders and drawn after (`_hook`).

Off on a terminal smaller than `config.SIDEBAR_MIN_COLUMNS` x
`SIDEBAR_MIN_ROWS`, and on one that cannot be drawn on by position
(`config.sidebar_capable`): there the screen is what it was without it.
"""
import atexit
import contextlib
import os
import shutil
import stat
import sys
import threading
import time

from aetheris import config, git_ops, statusline
from aetheris.config import S

REFRESH = 1.0                 # seconds between looks at what the panel shows

# Sub-agents at work, oldest first: {"model", "task", "since"}. Kept by
# `subagent.run`, and for the ones Attacca's agent delegates to, by
# `attacca_agent` (those also carry the event's "key").
RUNNING: list = []


def attacca_agent(key, task: str, status: str) -> None:
    """A `subagent_update` from Attacca: listed while running, dropped once over."""
    known = next((agent for agent in RUNNING if agent.get("key") == key), None)
    if status != "running":
        if known is not None:
            RUNNING.remove(known)
        return
    if known is None:
        RUNNING.append({"key": key, "model": "Attacca", "task": task or "sub-agent",
                        "since": time.monotonic()})
    else:
        known["task"] = task or known["task"]


def forget_attacca_agents() -> None:
    """The turn is over: none of its delegations is still running."""
    RUNNING[:] = [agent for agent in RUNNING if "key" not in agent]


# The files this conversation's tools changed, first change first. Kept by
# `tools._after_tool`, emptied by `/clear`.
CHANGED: list = []
CHANGED_SHOWN = 8             # the newest this many listed, the rest counted


def note_changed(paths) -> None:
    for path in paths or []:
        path = os.path.abspath(str(path))
        if path in CHANGED:
            CHANGED.remove(path)
        CHANGED.append(path)

# Set by `app`: what the session looks like (`app._status_info`).
info = lambda: {}             # noqa: E731
_live: list = []              # prompt_toolkit applications running now
_started = False
_last = None
_drawn = False                # whether a panel may be on screen to erase
_drawn_at = 0                 # the column it was drawn from

SYNC_ON, SYNC_OFF = "\033[?2026h", "\033[?2026l"   # drawn in one frame where supported


def _size():
    return shutil.get_terminal_size()


def _clip(text: str, width: int) -> str:
    """One row of the panel, padded to `width`: a short row covers what was there."""
    shown = config.clip_cells(text, width)
    return shown + " " * (width - sum(config.cell_width(char) for char in shown))


def _tokens(n) -> str:
    n = int(n or 0)
    return f"{n / 1000:.1f}k" if n >= 1000 else str(n)


def _attacca_usage():
    """Attacca's own count when it drives the turns ({} until its first), or None."""
    try:
        from aetheris import providers
        if not getattr(providers.current(), "drives_turns", False):
            return None
    except Exception:
        return None
    attacca = sys.modules.get("aetheris.attacca")     # never imported just for this
    return dict(getattr(attacca, "last_usage", {}) or {})


def _shown_path(path: str) -> str:
    try:
        relative = os.path.relpath(path)
    except ValueError:
        relative = path           # another drive on Windows
    if not relative.startswith(".."):
        return relative
    home = os.path.expanduser("~")
    return "~" + path[len(home):] if path.startswith(home + os.sep) else path


def _ago(seconds: float) -> str:
    seconds = int(seconds)
    return f"{seconds}s" if seconds < 60 else f"{seconds // 60}m{seconds % 60:02d}s"


def _context_rows(state: dict, width: int) -> list:
    rows = [(S.INFO, "Context")]
    attacca = _attacca_usage()
    used, window = int(state.get("used_tokens") or 0), int(state.get("window") or 0)
    if attacca is not None:
        # Attacca counts the session itself; what is held here is not it.
        if not attacca:
            rows.append((S.MUTED, "after the first turn"))
        if attacca.get("context_tokens") is not None:
            rows.append((S.GRAY, f"{_tokens(attacca['context_tokens'])} tokens in context"))
        if attacca.get("credits_used"):
            rows.append((S.GRAY, f"credits used {attacca['credits_used']}"))
    elif window:
        share = min(1.0, used / window)
        bar = width - 6
        filled = round(share * bar)
        rows.append((S.WARN if share > 0.8 else S.GRAY,
                     "█" * filled + "░" * (bar - filled) + f" {share:4.0%}"))
        rows.append((S.MUTED, f"{_tokens(used)} / {_tokens(window)} tokens"))
    else:
        rows.append((S.MUTED, f"{_tokens(used)} tokens"))
    return rows + [("", "")]


def _todo_rows(*_) -> list:
    items = list(config.TODOS)
    if not items:
        return []
    left = sum(1 for item in items if not item.get("done"))
    rows = [(S.INFO, f"Todo  {len(items) - left}/{len(items)}")]
    for item in items:
        done = item.get("done")
        rows.append((S.MUTED if done else S.WHITE,
                     f"{'✓' if done else '○'} {item.get('text', '')}"))
    return rows + [("", "")]


def _agent_rows(*_) -> list:
    if not RUNNING:
        return []
    rows = [(S.PURPLE, f"Sub-agents  {len(RUNNING)}")]
    now = time.monotonic()
    for agent in list(RUNNING):
        rows.append((S.GRAY, f"● {agent['model']}  {int(now - agent['since'])}s"))
        rows.append((S.MUTED, f"  {agent['task']}"))
    return rows + [("", "")]


def _mcp_rows(*_) -> list:
    """The MCP servers known so far, and how each is doing; none until loaded."""
    mcp = sys.modules.get("aetheris.mcp_client")     # never loaded just for this
    if mcp is None or not config.MCP_ENABLED:
        return []
    servers = list(getattr(mcp, "_servers", {}).values())
    if not servers:
        return []
    label = {"connected": (S.OK, "connected"), "failed": (S.ERR, "error"),
             "disabled": (S.MUTED, "disabled"), "idle": (S.MUTED, "not started")}
    connecting = getattr(mcp, "connecting", lambda server: False)
    rows = [(S.INFO, "MCP")]
    for server in servers:
        style, said = label.get(server.state, (S.MUTED, server.state))
        if connecting(server):
            style, said = S.MUTED, "connecting"     # start-up's, in the background
        if (server.state == "failed" and getattr(server, "www_authenticate", "")) \
                or (server.state == "connected" and getattr(server, "signed_out", False)):
            style, said = S.WARN, "sign in"
        elif server.state == "failed" and "cancelled" in getattr(server, "error", ""):
            style, said = S.MUTED, "cancelled"      # the person's Ctrl+C, not a fault
        rows.append((style, f"● {server.name}  {said}"))
    return rows + [("", "")]


def _job_rows(*_) -> list:
    """Background jobs and live interactive commands, while they run."""
    rows = []
    background = sys.modules.get("aetheris.background")
    jobs = [job for job in getattr(background, "_jobs", {}).values() if job.running] if background else []
    if jobs:
        rows.append((S.INFO, f"Background  {len(jobs)}"))
        rows += [(S.GRAY, f"● {_ago(job.seconds)}  {job.command}") for job in jobs]
        rows.append(("", ""))
    shells = sys.modules.get("aetheris.shell_session")
    live = [one for one in getattr(shells, "_sessions", {}).values() if one.alive] if shells else []
    if live:
        rows.append((S.INFO, f"Shells  {len(live)}"))
        rows += [(S.GRAY, f"$ {_ago(one.age)}  {one.command}") for one in live]
        rows.append(("", ""))
    return rows


def _changed_rows(*_) -> list:
    if not CHANGED:
        return []
    rows = [(S.INFO, f"Changed files  {len(CHANGED)}")]
    rows += [(S.GRAY, _shown_path(path)) for path in CHANGED[-CHANGED_SHOWN:][::-1]]
    if len(CHANGED) > CHANGED_SHOWN:
        rows.append((S.MUTED, f"+{len(CHANGED) - CHANGED_SHOWN} more"))
    return rows + [("", "")]


# The sections by the name `config.SIDEBAR_SECTIONS` has for each. Each is given
# the session's state and the width, and returns no rows while it has nothing.
SECTIONS = {"context": _context_rows, "todo": _todo_rows, "agents": _agent_rows,
            "jobs": _job_rows, "mcp": _mcp_rows, "files": _changed_rows}


_branch_cache = {"at": 0.0, "cwd": "", "branch": ""}


def _branch() -> str:
    """The checked-out branch, read from `.git/HEAD`; looked at every few seconds."""
    now, cwd = time.monotonic(), os.getcwd()
    if cwd == _branch_cache["cwd"] and now - _branch_cache["at"] < 5:
        return _branch_cache["branch"]
    branch, directory = "", cwd
    while True:
        dot_git = os.path.join(directory, ".git")
        if os.path.exists(dot_git):
            try:
                if os.path.isfile(dot_git):        # a worktree: "gitdir: <path>"
                    with open(dot_git, encoding="utf-8") as f:
                        dot_git = os.path.join(directory, f.read().split(":", 1)[1].strip())
                with open(os.path.join(dot_git, "HEAD"), encoding="utf-8") as f:
                    head = f.read().strip()
                branch = (head.split(":", 1)[1].strip().removeprefix("refs/heads/")
                          if head.startswith("ref:") else head[:7])   # detached: the commit
            except (OSError, IndexError):
                pass
            break
        parent = os.path.dirname(directory)
        if parent == directory:
            break
        directory = parent
    _branch_cache.update(at=now, cwd=cwd, branch=branch)
    return branch


def _footer(width: int) -> str:
    """Where the session works: the folder, and the git branch if there is one.

    Too long, it loses its start rather than its end, which names the folder
    and the branch.
    """
    try:
        cwd = os.getcwd()
    except OSError:     # deleted under the session: every print drew this panel
        return "(folder deleted)" if width >= 16 else ""
    home = os.path.expanduser("~")
    shown = "~" + cwd[len(home):] if cwd == home or cwd.startswith(home + os.sep) else cwd
    branch = _branch()
    text = f"{shown}:{branch}" if branch else shown
    if width < 2:
        return ""
    while text and sum(config.cell_width(char) for char in text) > width:
        text = "…" + text[2:]
    return text


# The person's own sections (`config.SIDEBAR_CUSTOM`). A file or a command is
# looked at on a thread, and what the last look found is what is drawn: neither
# a slow disk nor a slow command holds up the prompt.
OWN_TIMEOUT = 10.0            # seconds a command gets
OWN_RETRY = 30                # seconds at most until one that failed is tried again
_own: dict = {}               # name -> {"rows", "due", "running", "problem"}
_own_lock = threading.Lock()


def _own_file(path: str, from_end: bool) -> str:
    """The start or the end of a file, "" when it is not there."""
    from aetheris import vault
    path = os.path.expanduser(path)
    try:
        # A link in a cloned project could put a private key on a shared screen.
        # A path the person wrote in full, or out of the folder, is their choice.
        if not os.path.isabs(path):
            here = os.path.realpath(os.getcwd())
            if (git_ops._is_within(os.path.normpath(os.path.join(here, path)), here)
                    and not git_ops._is_within(os.path.realpath(path), here)):
                raise ValueError("a link out of this folder")
        # A pipe or a device may never end. Not waited for either, should one
        # take the file's place in between.
        if not stat.S_ISREG(os.stat(path).st_mode):
            raise ValueError("not a file")
        with open(path, "rb", opener=lambda name, flags:
                  os.open(name, flags | getattr(os, "O_NONBLOCK", 0))) as f:
            found = os.fstat(f.fileno())
            if not stat.S_ISREG(found.st_mode):
                raise ValueError("not a file")
            skipped = from_end and found.st_size > statusline.OUTPUT_BYTES
            if skipped:
                f.seek(found.st_size - statusline.OUTPUT_BYTES)
            raw = f.read(statusline.OUTPUT_BYTES)
    except (FileNotFoundError, NotADirectoryError):
        return ""
    except OSError as error:
        raise ValueError(f"cannot be read: {error.strerror}") from None
    if skipped:
        whole = raw.partition(b"\n")[2]             # not half a line, unless it is all there is
        raw = whole if whole.strip() else raw
    return vault._decoded(raw)


def _own_text(text: str, section: dict) -> list:
    """The lines of `text` the section shows, colours and other escapes taken out."""
    found = [(S.GRAY, line.expandtabs(4).rstrip())
             for line in statusline._ESCAPE.sub("", text).strip("\r\n").splitlines()]
    if not any(line for _, line in found):
        return []
    count = section["lines"]
    return found[-count:] if section["from"] == "end" else found[:count]


def _own_look(name: str, section: dict, state: dict) -> None:
    wait = section["every"]
    try:
        if section["kind"] == "file":
            text, problem = _own_file(section["value"], section["from"] == "end"), ""
        else:
            text, problem = statusline.execute(section["value"], statusline.payload(state),
                                               OWN_TIMEOUT, section["from"] == "end")
    except Exception as error:
        text, problem = "", str(error) or type(error).__name__
    rows = _own_text(text, section)
    if problem:
        rows, wait = [(S.ERR, f"✗ {problem}")], min(wait, OWN_RETRY)
    with _own_lock:
        _own[name] = {"rows": rows, "due": time.monotonic() + wait, "running": False,
                      "problem": problem}


def _own_rows(name: str, state: dict) -> list:
    section = config.SIDEBAR_CUSTOM[name]
    if section["problem"]:
        rows = [(S.ERR, f"✗ {section['problem']}")]
    elif section["kind"] == "text":
        rows = _own_text(section["value"], section)
    else:
        with _own_lock:
            seen = _own.setdefault(name, {"rows": [], "due": 0.0, "running": False,
                                          "problem": ""})
            look = not seen["running"] and time.monotonic() >= seen["due"]
            seen["running"] = seen["running"] or look
            rows = seen["rows"]
        if look:
            threading.Thread(target=_own_look, args=(name, section, state), daemon=True,
                             name="sidebar-own").start()
    return [(S.INFO, section["title"]), *rows, ("", "")] if rows else []


def lines(height: int, width: int) -> list:
    """What the panel shows, one (style, text) per row, at most `height` rows."""
    state = {}
    try:
        state = info() or {}
    except Exception:
        pass
    rows = [(S.BOLD + S.WHITE, config.SESSION_TITLE or "(untitled)")]
    model = state.get("model_label") or state.get("model") or ""
    if model:
        rows.append((S.MUTED, f"{model} · {state.get('mode', '')}".rstrip(" ·")))
    rows.append(("", ""))

    for name in config.SIDEBAR_SECTIONS:
        try:
            rows += (SECTIONS[name](state, width) if name in SECTIONS
                     else _own_rows(name, state))
        except Exception:
            pass                  # a section that cannot be read is left out

    # The folder at the bottom, as opencode has it; the sections give way to it.
    body = rows[:max(0, height - 2)]
    return body + [("", "")] * (height - 1 - len(body)) + [(S.MUTED, _footer(width))]


def _moved_off(x: int, size) -> str:
    """The columns the panel stood in before the terminal was widened, erased.

    Wider, the panel is drawn further right, and the columns it stood in are
    the transcript's now. Left as they were, its old rule and text stayed
    beside the transcript and scrolled into the scrollback with it. Rows are
    reached relative to the cursor, so the row being written keeps what has
    been written on it (`screen.ledger`'s cells).
    """
    global _drawn_at
    if not _drawn or not 0 < _drawn_at < x:
        return ""
    old, _drawn_at = _drawn_at, x
    from aetheris import screen
    out = ["\0337"]
    for k in range(1, size.lines):
        # Up and down from the cursor: a move past the edge stops there.
        out.append(f"\0338\033[{k}A\033[{old}G\033[{x - old}X")
        out.append(f"\0338\033[{k}B\033[{old}G\033[{x - old}X")
    start = max(old, screen.ledger._used + 1)
    if start < x:
        out.append(f"\0338\033[{start}G\033[{x - start}X")
    return "".join(out) + "\0338"


def paint() -> str:
    """The panel, drawn at its place, with the cursor put back where it was."""
    global _drawn, _drawn_at
    size = _size()
    inner = config.SIDEBAR_WIDTH - 3        # the rule, a space, and the last column left free
    x = size.columns - config.SIDEBAR_WIDTH + 1
    shown = lines(size.lines, inner)
    # No wrapping at the right edge: terminals disagree on how wide an emoji is,
    # and a row wider than it was counted would go on over the transcript.
    out = [_moved_off(x, size), "\0337\033[?7l"]
    for row in range(size.lines):
        style, text = shown[row] if row < len(shown) else ("", "")
        out.append(f"\033[{row + 1};{x}H\033[0m{S.MUTED}│{S.R} {style}{_clip(text, inner)}{S.R}")
    out.append("\033[?7h\0338")
    _drawn, _drawn_at = True, x
    return "".join(out)


def clear(size=None) -> str:
    """The panel's columns erased on every row, the cursor put back."""
    size = size or _size()
    x = size.columns - config.SIDEBAR_WIDTH + 1
    return (_moved_off(x, size) + "\0337"
            + "".join(f"\033[{row + 1};{x}H\033[K" for row in range(size.lines)) + "\0338")


def withdraw() -> str:
    """The panel last drawn erased, once it is no longer shown.

    Narrowing the terminal by a column or two leaves most of it on screen: the
    columns it stood in are erased where it was drawn, which on a terminal now
    too small for it is still beside the transcript, not over it.
    """
    global _drawn
    if not _drawn:
        return ""
    _drawn = False
    size = _size()
    if _drawn_at > size.columns:
        return ""                 # cut off with the columns it stood in
    return "\0337" + "".join(f"\033[{row + 1};{_drawn_at}H\033[K"
                              for row in range(size.lines)) + "\0338"


def _prompt_open() -> bool:
    return bool(_live)


_aside = 0                    # lines `input()` is waiting for now (`aside`)


@contextlib.contextmanager
def aside():
    """The panel off the screen while `input()` waits for a line.

    The terminal echoes the Enter that ends the line itself, past the
    recorder. On the bottom row that newline scrolls the top row into the
    scrollback with the panel's row still on it. Drawn again once the line
    is in.
    """
    global _aside
    from aetheris import screen
    with screen.ledger.lock:
        _aside += 1
        if _drawn and not _prompt_open():
            sys.__stdout__.write(clear())
            sys.__stdout__.flush()
    try:
        yield
    finally:
        with screen.ledger.lock:
            _aside -= 1
            if not _aside and not _prompt_open() and config.sidebar_shown():
                sys.__stdout__.write(paint())
                sys.__stdout__.flush()


def around(text: str) -> str:
    """`text` as the recorder sends it with the panel shown.

    A newline may scroll a row into the scrollback, so the panel is taken off
    first and drawn again after; erasing the screen takes it too. While a
    prompt is open it is prompt_toolkit that writes this, above the prompt,
    and draws the prompt again after - which draws the panel (`_hook`).
    """
    if not text:
        return text
    if "\n" in text:
        if _prompt_open() or _aside:
            return clear() + text
        return SYNC_ON + clear() + text + paint() + SYNC_OFF
    if not _prompt_open() and not _aside and "\033[" in text and "J" in text:
        return text + paint()
    return text


def narrow(output) -> None:
    """Tell prompt_toolkit's `output` the transcript's width, not the terminal's."""
    if getattr(output, "_sidebar_narrowed", False):
        return
    real = output.get_size

    def get_size():
        size = real()
        if config.sidebar_shown(os.terminal_size((size.columns, size.rows))):
            return type(size)(rows=size.rows, columns=size.columns - config.SIDEBAR_WIDTH)
        return size

    output.get_size = get_size
    output._sidebar_narrowed = True


def _hook() -> None:
    """Every prompt_toolkit render - the prompt, a picker, a question - kept off
    the panel and followed by it, and every application known while it runs.

    The panel is erased before the render as well, because a render that needs
    more rows scrolls them up from the bottom, and the top row goes to the
    scrollback with whatever is on it.
    """
    from prompt_toolkit.application import Application
    from prompt_toolkit.renderer import Renderer
    render, run_async = Renderer.render, Application.run_async

    def rendered(self, app, layout, is_done=False):
        narrow(self.output)
        shown = config.sidebar_shown()
        if not shown:
            gone = withdraw()
            if gone:
                self.output.write_raw(gone)
            return render(self, app, layout, is_done)
        self.output.write_raw(SYNC_ON + clear())
        try:
            render(self, app, layout, is_done)
        finally:
            # Always ended: a terminal left in a synchronized update stops drawing.
            self.output.write_raw(paint() + SYNC_OFF)
            self.output.flush()

    async def running(self, *args, **kwargs):
        _live.append(self)
        try:
            return await run_async(self, *args, **kwargs)
        finally:
            _live.remove(self)

    Renderer.render, Application.run_async = rendered, running


def _tick() -> None:
    global _last
    from aetheris import typebox
    while True:
        time.sleep(REFRESH)
        try:
            if not config.sidebar_shown():
                _last = None
                if _drawn:
                    if _prompt_open():
                        for app in list(_live):
                            app.invalidate()      # the render takes it off
                    else:
                        from aetheris import screen
                        with screen.ledger.lock:
                            sys.__stdout__.write(typebox.between(withdraw()))
                            sys.__stdout__.flush()
                continue
            size = _size()
            now = lines(size.lines, config.SIDEBAR_WIDTH - 3)
            if _prompt_open():
                if now != _last:
                    for app in list(_live):
                        app.invalidate()
            elif not _aside:
                from aetheris import screen
                with screen.ledger.lock:
                    sys.__stdout__.write(typebox.between(paint()))
                    sys.__stdout__.flush()
            _last = now
        except Exception:
            pass                  # a panel not refreshed is not worth a crash


def _erase_on_exit() -> None:
    global _drawn
    if _drawn and config.sidebar_shown():
        try:
            sys.__stdout__.write(clear())
            sys.__stdout__.flush()
        except Exception:
            pass
    # And no more: after `/restart` the terminal is another program's, while on
    # Windows this one waits for it with `_tick` still running.
    config._sidebar_held, _drawn = True, False


_held_from = 0


def hold() -> None:
    """No panel while startup asks about trust and connects its MCP servers:
    those rows are long, and are read once, at the terminal's full width."""
    global _held_from
    from aetheris import screen
    config._sidebar_held = True
    _held_from = screen.ledger.count


def release() -> None:
    """The panel from here on. What startup printed while it was held is
    scrolled into the scrollback first, whole, so the panel is not drawn over
    rows that were laid out at the full width."""
    if not config._sidebar_held:
        return
    config._sidebar_held = False
    from aetheris import screen
    size = _size()
    if not config.sidebar_shown(size) or screen.ledger.count == _held_from:
        return
    with screen.ledger.lock:
        sys.__stdout__.write("\n" * size.lines + "\033[H")
        sys.__stdout__.flush()


def start() -> None:
    """Keep the panel current while nothing else draws it. Once per process."""
    global _started
    if _started:
        return
    _started = True
    try:
        _hook()
    except Exception:
        pass                      # without prompt_toolkit there is nothing to hook
    threading.Thread(target=_tick, daemon=True, name="sidebar").start()
    atexit.register(_erase_on_exit)
