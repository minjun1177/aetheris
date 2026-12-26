"""`/doctor`: what is wrong with this install, on one screen, and how to fix it.

Each check is a function in `CHECKS` returning `Line`s. A check that throws is
itself a `fail` line - the screen that says what is broken must not be the
thing that breaks. Read-only: nothing here changes a setting or a file.
Later features add their own checks by appending to `CHECKS`.
"""

import shutil
import sys
import threading
import time
from collections import namedtuple

from aetheris import __version__, config, paths
from aetheris.config import S

Line = namedtuple("Line", "status name detail fix")   # status: ok | warn | fail

PROBE_TIMEOUT = 5.0
VERSION_TIMEOUT = 3.0

_probe = True           # set by `checks`: whether the provider is really asked


def _within(call, seconds: float):
    """`call()`'s result, the exception it raised, or None if it took too long.

    A daemon thread rather than an executor: a pool's worker is joined at exit,
    so a provider that never answers would hold `/exit` for as long as it hangs.
    """
    box = []
    worker = threading.Thread(target=lambda: box.append(_attempt(call)), daemon=True,
                              name="doctor-probe")
    worker.start()
    worker.join(seconds)
    return box[0] if box else None


def _attempt(call):
    try:
        call()
        return True
    except BaseException as error:
        return error


def _python() -> list:
    from aetheris import update
    how = update.how_installed()
    detail = f"Python {sys.version.split()[0]}, aetheris {__version__}"
    if how and how[0]:
        detail += f", installed with {how[0]}"
    if sys.version_info < (3, 10):
        return [Line("fail", "python", detail, "Aetheris needs Python 3.10 or newer")]
    return [Line("ok", "python", detail, "")]


def _version() -> list:
    from aetheris import update
    state = update._read_state()
    seen = str(state.get("latest") or "")
    if time.time() - update._checked(state) >= update.CHECK_EVERY:
        try:
            seen = update.latest(timeout=VERSION_TIMEOUT)
        except Exception as error:
            return [Line("warn", "version", f"PyPI could not be asked ({error})", "")]
    if seen and update.newer(seen):
        return [Line("warn", "version", f"{__version__} here, {seen} on PyPI", "run /update")]
    if not seen:
        return [Line("ok", "version", f"{__version__} (the newest is not known yet)", "")]
    return [Line("ok", "version", f"{__version__} is the newest", "")]


def _provider() -> list:
    from aetheris import providers
    provider = providers.current()
    name = f"{provider.label or provider.name} · {provider.model or 'no model'}"
    problem = provider.ready()
    if problem:
        # /connect cannot start a stopped daemon.
        fix = ("start it - ollama serve - or /connect another provider"
               if provider.name == "ollama" and "not running" in problem else "/connect to set it up")
        return [Line("fail", "provider", f"{name}: {problem}", fix)]
    if not _probe:
        return [Line("ok", "provider", f"{name} (not contacted)", "")]
    outcome = _within(provider.list_models, PROBE_TIMEOUT)
    if outcome is None:
        return [Line("fail", "provider", f"{name}: no answer in {PROBE_TIMEOUT:g}s",
                     "check the network or the server, or /connect another")]
    if isinstance(outcome, BaseException):
        return [Line("fail", "provider", f"{name}: {outcome}", "/connect to fix the key or model")]
    return [Line("ok", "provider", f"{name} answered", "")]


def _config_files() -> list:
    from aetheris import commands, hooks, mcp_client, permissions, providers, tui
    problems = (list(config.SETTINGS_PROBLEMS) + list(filter(None, [providers.file_problem]))
                + list(permissions.errors) + list(hooks.errors)
                + list(getattr(mcp_client.load_servers, "errors", [])))
    try:
        problems += list(commands.discover(tui.reserved_names())[1])
    except Exception as error:
        problems.append(f"custom commands: {error}")
    lines = [Line("fail", "config", problem, "mend the file" if "cannot be read" in problem
                  else "fix or remove the entry") for problem in problems]
    waiting = list(hooks.untrusted) + list(mcp_client.untrusted) + list(permissions.untrusted)
    for path in dict.fromkeys(waiting):
        lines.append(Line("warn", "config", f"{path} is not trusted, so it is not used",
                          "/restart in this folder to be asked about it"))
    return lines or [Line("ok", "config", "every config file reads", "")]


def _mcp() -> list:
    from aetheris import mcp_client
    servers = mcp_client.all_servers()
    if not servers:
        return [Line("ok", "mcp", "no servers configured", "")]
    lines = [Line("ok", "mcp", mcp_client.status_summary(), "")]
    for server in servers:
        if server.state == "failed":
            lines.append(Line("fail", "mcp", f"{server.name}: {mcp_client.short_error(server.error)}",
                              f"/mcp to see it, /mcp connect {server.name}"))
    return lines


def _plugins() -> list:
    from aetheris import plugins
    found = plugins.discover()
    lines = [Line("warn", f"plugin {p.name}", p.problem, "/plugin remove it, or reinstall it")
             for p in found if p.problem]
    if found:
        lines.insert(0, Line("ok", "plugins", f"{len(plugins.active())} in use of {len(found)}", ""))
    return lines


_TOOLS = (
    ("git", "warn", "/undo and auto-commit need it: install git"),
    ("rg", "warn", "search is faster with ripgrep: install ripgrep"),
)


def _external_tools() -> list:
    lines = []
    for name, missing, fix in _TOOLS:
        found = paths.which(name)
        lines.append(Line("ok", name, found, "") if found else Line(missing, name, "not found", fix))
    return lines


def _clipboard() -> list:
    from aetheris import clipimage
    if clipimage.readers():
        return [Line("ok", "clipboard", "Ctrl+V can paste a picture", "")]
    return [Line("warn", "clipboard", "no clipboard reader here (SSH, or no display)",
                 "on Linux install wl-clipboard or xclip; on macOS pngpaste helps")]


def _terminal() -> list:
    size = shutil.get_terminal_size()
    # The process's own stdout: `sys.stdout` is a buffer while /doctor's
    # report is held for the viewer, and it called a real terminal piped.
    try:
        tty = bool(sys.__stdout__) and sys.__stdout__.isatty()
    except (ValueError, OSError):       # closed
        tty = False
    detail = f"{'a terminal' if tty else 'not a terminal'}, {size.columns}x{size.lines}"
    if not tty:
        return [Line("warn", "terminal", detail, "output is piped; colours and the prompt are off")]
    if size.columns < 60:
        return [Line("warn", "terminal", detail, "wider than 60 columns reads better")]
    return [Line("ok", "terminal", detail, "")]


def _status_line() -> list:
    from aetheris import statusline
    command = statusline.command()
    if not command:
        return [Line("ok", "statusline", "none set", "")]
    if statusline.last_error:
        return [Line("warn", "statusline", statusline.last_error,
                     "fix the command, or /set STATUS_LINE_COMMAND to another")]
    return [Line("ok", "statusline", command, "")]


def _sandbox() -> list:
    from aetheris import sandbox
    ok, hint = sandbox.available()
    on = bool(config.SANDBOX)
    if not ok:
        return [Line("fail" if on else "warn", "sandbox",
                     "on, but not available: commands are refused" if on else
                     "not available here: /set SANDBOX on would refuse commands", hint)]
    if sandbox.PLATFORM == "win32":
        return [Line("ok", "sandbox", ("on" if on else "available, off") +
                     " (low-integrity token; the network is not blocked)", "")]
    net = "network allowed" if config.SANDBOX_NETWORK else "network blocked"
    return [Line("ok", "sandbox", ("on" if on else "available, off") + f" ({net})", "")]


def _sidebar() -> list:
    """The sections the person made, and the ones whose command or file fails."""
    from aetheris import sidebar
    if not config.SIDEBAR_CUSTOM:
        return [Line("ok", "sidebar", "no sections of your own", "")]
    failing = [(section["title"], problem) for name, section in config.SIDEBAR_CUSTOM.items()
               if (problem := section["problem"] or sidebar._own.get(name, {}).get("problem"))]
    if failing:
        return [Line("warn", "sidebar", f"{title}: {problem}",
                     f"fix it in {config.SIDEBAR_FILE}, then /restart") for title, problem in failing]
    return [Line("ok", "sidebar", ", ".join(section["title"] for section in
                                            config.SIDEBAR_CUSTOM.values()), "")]


CHECKS = [_python, _version, _provider, _config_files, _mcp, _plugins, _external_tools,
          _clipboard, _terminal, _status_line, _sidebar, _sandbox]


def checks(probe_provider: bool = True) -> list:
    """Every check's lines, in order. Never raises."""
    global _probe
    _probe = probe_provider
    lines = []
    for check in list(CHECKS):
        try:
            lines.extend(check())
        except Exception as error:
            name = getattr(check, "__name__", "check").strip("_") or "check"
            lines.append(Line("fail", name, f"{type(error).__name__}: {error}",
                              "this check itself failed; please report it"))
    return lines


_MARK = {"ok": ("✓", "OK"), "warn": ("!", "WARN"), "fail": ("✗", "ERR")}


def render(lines) -> str:
    width = max((len(line.name) for line in lines), default=0)
    out = [f"\n  {S.BOLD}{S.ACCENT}Doctor{S.R}"]
    for line in lines:
        mark, colour = _MARK.get(line.status, ("?", "MUTED"))
        out.append(f"  {getattr(S, colour)}{mark}{S.R} {line.name.ljust(width)}  {line.detail}")
        if line.fix and line.status != "ok":
            out.append(f"  {' ' * (width + 4)}{S.MUTED}→ {line.fix}{S.R}")
    bad = sum(1 for line in lines if line.status == "fail")
    warned = sum(1 for line in lines if line.status == "warn")
    out.append(f"\n  {S.MUTED}{bad} problem(s), {warned} warning(s){S.R}\n")
    return "\n".join(out)

