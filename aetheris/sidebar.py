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
import os
import shutil
import sys
import threading
import time

from aetheris import config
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
    out, used = [], 0
    for char in text:
        cells = config.cell_width(char)
        if used + cells > width:
            return "".join(out)[:-1] + "…" if out else ""
        out.append(char)
        used += cells
    return "".join(out) + " " * (width - used)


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

    rows.append((S.INFO, "Context"))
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
    rows.append(("", ""))

    # Todo and sub-agents come and go: a section only while it has something.
    items = list(config.TODOS)
    if items:
        left = sum(1 for item in items if not item.get("done"))
        rows.append((S.INFO, f"Todo  {len(items) - left}/{len(items)}"))
        for item in items:
            done = item.get("done")
            rows.append((S.MUTED if done else S.WHITE,
                         f"{'✓' if done else '○'} {item.get('text', '')}"))
        rows.append(("", ""))

    if RUNNING:
        rows.append((S.PURPLE, f"Sub-agents  {len(RUNNING)}"))
        now = time.monotonic()
        for agent in list(RUNNING):
            rows.append((S.GRAY, f"● {agent['model']}  {int(now - agent['since'])}s"))
            rows.append((S.MUTED, f"  {agent['task']}"))
        rows.append(("", ""))
    return rows[:height]


def paint() -> str:
    """The panel, drawn at its place, with the cursor put back where it was."""
    global _drawn, _drawn_at
    size = _size()
    inner = config.SIDEBAR_WIDTH - 3        # the rule, a space, and the last column left free
    x = size.columns - config.SIDEBAR_WIDTH + 1
    shown = lines(size.lines, inner)
    out = ["\0337"]
    for row in range(size.lines):
        style, text = shown[row] if row < len(shown) else ("", "")
        out.append(f"\033[{row + 1};{x}H\033[0m{S.MUTED}│{S.R} {style}{_clip(text, inner)}{S.R}")
    out.append("\0338")
    _drawn, _drawn_at = True, x
    return "".join(out)


def clear(size=None) -> str:
    """The panel's columns erased on every row, the cursor put back."""
    size = size or _size()
    x = size.columns - config.SIDEBAR_WIDTH + 1
    return "\0337" + "".join(f"\033[{row + 1};{x}H\033[K" for row in range(size.lines)) + "\0338"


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
        if _prompt_open():
            return clear() + text
        return SYNC_ON + clear() + text + paint() + SYNC_OFF
    if not _prompt_open() and "\033[" in text and "J" in text:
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
                            sys.__stdout__.write(withdraw())
                            sys.__stdout__.flush()
                continue
            size = _size()
            now = lines(size.lines, config.SIDEBAR_WIDTH - 3)
            if _prompt_open():
                if now != _last:
                    for app in list(_live):
                        app.invalidate()
            else:
                from aetheris import screen
                with screen.ledger.lock:
                    sys.__stdout__.write(paint())
                    sys.__stdout__.flush()
            _last = now
        except Exception:
            pass                  # a panel not refreshed is not worth a crash


def _erase_on_exit() -> None:
    if _drawn and config.sidebar_shown():
        try:
            sys.__stdout__.write(clear())
            sys.__stdout__.flush()
        except Exception:
            pass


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
