"""Commands of the person's own, run before a tool, after one, and when a turn ends.

The permission rules answer one question about a call - may it run - and only
with yes, no or ask. What they cannot do is *look* at it with a program of the
person's choosing: refuse a `run_cmd` whose command fails a check, format a file
the moment it is written, post a note when a long turn finishes. A hook is that
program.

Two files, both optional, read in this order and both used:

* `~/.aetheris/hooks.json` - the person's own;
* `.hooks.json` in the working directory - the project's. A command in it runs
  on this machine as the person, so it is used only once trusted (`trust.py`),
  exactly as `.mcp.json` is.

The shape:

    {
      "pre_tool":  [{"match": "run_cmd(git push*)", "command": "./check-push"}],
      "post_tool": [{"match": "edit_file", "command": "ruff format \\"$AETHERIS_FILES\\""}],
      "turn_end":  [{"command": "notify-send aetheris done"}]
    }

`match` is a permission rule - `tool` or `tool(pattern)`, matched the way
`/perms` matches - and may be left out to mean every tool. A hook is given the
call as one JSON object on stdin and as `AETHERIS_EVENT`, `AETHERIS_TOOL` and
`AETHERIS_FILES` (the files the call names, one per line) in its environment.
The environment has no provider keys in it, as `run_cmd`'s has none.

A `pre_tool` hook that exits non-zero refuses the call, and what it printed is
the reason the model is given. A `post_tool` hook cannot take back what already
ran, so a non-zero exit adds what it printed to the result instead - a formatter
that found a syntax error is worth telling the model about. A `turn_end` hook is
told the turn's outcome and only ever prints.

Claude Code's hook files work as they are. A file with a top-level `"hooks"`
object - `~/.claude/settings.json`, a project's `.claude/settings.json` and
`.claude/settings.local.json`, a plugin's `hooks/hooks.json` - is read in
Claude Code's format, with its events, its stdin and its exit codes and JSON
output (`run_event`; docs/hooks.md). Its names are translated by `claudecompat`.
"""

import atexit
import json
import os
import re
import subprocess
import threading

from aetheris import claudecompat
from aetheris import config
from aetheris import paths

AETHERIS_EVENTS = ("pre_tool", "post_tool", "turn_end")
CLAUDE_EVENTS = ("PreToolUse", "PostToolUse", "PostToolUseFailure", "PermissionRequest",
                 "UserPromptSubmit", "Stop", "SubagentStart", "SubagentStop",
                 "SessionStart", "SessionEnd", "PreCompact", "Notification")
EVENTS = AETHERIS_EVENTS + CLAUDE_EVENTS
PROJECT_CONFIG_FILE = ".hooks.json"
# Where the exit code 2 of a Claude Code hook means "no", and the reason is stderr.
_BLOCKING = ("PreToolUse", "PostToolUse", "PostToolUseFailure", "UserPromptSubmit", "Stop",
             "SubagentStop")
_TOOL_EVENTS = ("PreToolUse", "PostToolUse", "PostToolUseFailure", "PermissionRequest")
# Sources whose files need trust before a command in them runs.
_PROJECT_SOURCES = ("project", "claude-project")
STOP_LIMIT = 3          # blocks of a Stop hook in a row before the turn ends anyway


def user_config_file() -> str:
    """Read at call time: the tests move the home."""
    return paths.state("hooks.json")


def config_paths() -> list:
    """(source, path) pairs, in the order their hooks run."""
    found = [("user", user_config_file())]
    if config.CLAUDE_COMPAT:
        found.append(("claude-user", os.path.join(os.path.expanduser("~"), ".claude",
                                                  "settings.json")))
    found.append(("project", os.path.abspath(PROJECT_CONFIG_FILE)))
    for name in ("settings.json", "settings.local.json"):
        found.append(("claude-project", os.path.abspath(os.path.join(".claude", name))))
    from aetheris import plugins
    return found + plugins.contributions("hooks")


def defines_hooks(path: str) -> bool:
    """Whether a file would contribute hooks: `.claude/settings.json` mostly would not."""
    try:
        with open(path, "r", encoding="utf-8-sig") as handle:
            data = json.load(handle)
    except Exception:
        return os.path.basename(path) == PROJECT_CONFIG_FILE     # say it cannot be read
    if not isinstance(data, dict):
        return False
    return os.path.basename(path) == PROJECT_CONFIG_FILE or isinstance(data.get("hooks"), dict)


class Hook:
    __slots__ = ("event", "match", "command", "source", "claude", "timeout", "plugin_root",
                 "background", "args", "shell")

    def __init__(self, event: str, match: str, command: str, source: str,
                 claude: bool = False, timeout: int = 0, plugin_root: str = "",
                 background: bool = False, args: list | None = None, shell: str = ""):
        self.event, self.match, self.command, self.source = event, match, command, source
        self.claude, self.timeout, self.plugin_root = claude, timeout, plugin_root
        self.background = background
        self.args = args            # Claude Code's exec form: no shell, these as argv
        self.shell = shell          # "bash", "powershell" or "" (the default)


_hooks: list = []
_loaded = False
errors: list = []
file_problem = ""               # what is wrong with the home's file as a whole, for start-up
# Project files that are there but not trusted, so none of their hooks run.
untrusted: list = []


def load(force: bool = False) -> list:
    """Every hook from every file that may be used. Never raises."""
    global _loaded, file_problem
    if _loaded and not force:
        return _hooks
    from aetheris import atomic, permissions, trust
    file_problem = ""
    _hooks.clear()
    errors.clear()
    untrusted.clear()
    for source, path in config_paths():
        if not os.path.isfile(path):
            if source == "user":
                atomic.forget_copy(path)
            continue
        if source in _PROJECT_SOURCES and not trust.is_trusted(path):
            if defines_hooks(path):
                untrusted.append(path)
            continue
        try:
            if source == "user":
                data, file_problem = atomic.read_or_backup(path)
                if data is None:
                    file_problem += ", so none of its hooks run"
                if file_problem:
                    errors.append(file_problem)
                if data is None:
                    continue
            else:
                with open(path, "r", encoding="utf-8-sig") as handle:
                    data = json.load(handle)
        except (OSError, ValueError) as error:
            errors.append(f"{path}: cannot be read ({error})")
            continue
        if not isinstance(data, dict):
            errors.append(f"{path}: does not hold a JSON object")
            continue
        if isinstance(data.get("hooks"), dict):
            _load_claude(data["hooks"], path, source)
            continue
        if source in ("claude-user", "claude-project") or source.startswith("plugin"):
            continue                    # a settings file with no hooks in it
        for event, entries in data.items():
            if event not in AETHERIS_EVENTS:
                errors.append(f"{path}: '{event}' is not an event - "
                              f"use {', '.join(AETHERIS_EVENTS)}")
                continue
            if not isinstance(entries, list):
                errors.append(f"{path}: {event} is not a list")
                continue
            for entry in entries:
                if not isinstance(entry, dict) or not isinstance(entry.get("command"), str) \
                        or not entry["command"].strip():
                    errors.append(f"{path}: a {event} entry has no command")
                    continue
                match = entry.get("match", "*")
                if not isinstance(match, str) or not match.strip():
                    match = "*"
                match = match.strip()
                problem = permissions.rule_problem(match) if match != "*" else ""
                if problem:
                    errors.append(f"{path}: {event} match '{match}' ignored - {problem}")
                    continue
                _hooks.append(Hook(event, match, entry["command"].strip(), path))
    _loaded = True
    return _hooks


def _load_claude(table: dict, path: str, source: str) -> None:
    """Hooks in Claude Code's format: {event: [{matcher, hooks: [{type, command, ...}]}]}."""
    if source.startswith("plugin"):
        from aetheris import plugins
        root = plugins.root_of(path) or os.path.dirname(os.path.dirname(path))
    else:
        root = ""
    for event, groups in table.items():
        if event not in CLAUDE_EVENTS:
            continue                    # an event Claude Code has and this does not
        if not isinstance(groups, list):
            errors.append(f"{path}: {event} is not a list")
            continue
        for group in groups:
            entries = group.get("hooks") if isinstance(group, dict) else None
            if not isinstance(entries, list):
                errors.append(f"{path}: a {event} entry has no hooks list")
                continue
            matcher = group.get("matcher", "")
            matcher = matcher.strip() if isinstance(matcher, str) else ""
            for entry in entries:
                kind = entry.get("type", "command") if isinstance(entry, dict) else ""
                if kind != "command":
                    errors.append(f"{path}: a {event} hook of type '{kind}' is not supported "
                                  "and is skipped")
                    continue
                command = entry.get("command")
                if not isinstance(command, str) or not command.strip():
                    errors.append(f"{path}: a {event} entry has no command")
                    continue
                timeout = entry.get("timeout")
                args = entry.get("args")
                if args is not None and not (isinstance(args, list)
                                             and all(isinstance(a, str) for a in args)):
                    errors.append(f"{path}: a {event} hook's args is not a list of strings "
                                  "and is skipped")
                    continue
                shell = entry.get("shell") if entry.get("shell") in ("bash", "powershell") else ""
                _hooks.append(Hook(
                    event, matcher or "*", command.strip(), path, claude=True,
                    timeout=timeout if isinstance(timeout, (int, float))
                    and not isinstance(timeout, bool) and timeout > 0 else 0,
                    plugin_root=root, background=entry.get("async") is True,
                    args=args, shell=shell))


def hooks_for(event: str, tool: str = "", arguments: dict | None = None) -> list:
    """The hooks that apply to this event - and, for a tool event, this call."""
    if not config.HOOKS_ENABLED:
        return []
    from aetheris import permissions
    # Every file the call names, as a deny rule looks at it: a guard on
    # `write_file(locked/*)` was not asked about a multi_edit or a copy there.
    calls = ([{"filepath": path} for path in _files_named(tool, arguments)]
             if tool == "multi_edit" else []) or [arguments or {}]
    chosen = []
    for hook in load():
        if hook.event != event:
            continue
        if event != "turn_end" and hook.match != "*" \
                and not any(permissions.stops(hook.match, tool, call) for call in calls):
            continue
        chosen.append(hook)
    return chosen


def _files_named(tool: str, arguments: dict) -> list:
    from aetheris import tools
    try:
        return tools._target_paths(tool, arguments)
    except Exception:
        return []


def _trim(text: str) -> str:
    limit = max(200, int(config.HOOK_OUTPUT_CHARS))
    text = (text or "").strip()
    return text if len(text) <= limit else text[:limit] + "\n...[hook output trimmed]"


def _run(hook: Hook, payload: dict, files: list) -> tuple:
    """(exit status, what it printed). A hook that cannot start is a failure."""
    from aetheris import providers
    environment = providers.child_environment()
    environment.update({"AETHERIS_EVENT": payload.get("event", ""),
                        "AETHERIS_TOOL": payload.get("tool", ""),
                        "AETHERIS_FILES": "\n".join(files)})
    try:
        done = subprocess.run(
            hook.command, shell=True, input=json.dumps(payload, ensure_ascii=False,
                                                       default=str),
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=max(1, int(config.HOOK_TIMEOUT)), env=environment,
            cwd=os.getcwd())
    except subprocess.TimeoutExpired:
        return 124, f"timed out after {config.HOOK_TIMEOUT}s"
    except OSError as error:
        return 127, f"could not start: {error}"
    printed = "\n".join(part for part in (done.stdout, done.stderr) if part and part.strip())
    return done.returncode, _trim(printed)


def before_tool(tool: str, arguments: dict) -> str:
    """The refusal a `pre_tool` hook gave this call, or "" to let it run."""
    hooks = hooks_for("pre_tool", tool, arguments)
    if not hooks:
        return ""
    files = _files_named(tool, arguments)
    payload = {"event": "pre_tool", "tool": tool, "arguments": arguments,
               "files": files, "cwd": os.getcwd()}
    for hook in hooks:
        status, printed = _run(hook, payload, files)
        if status != 0:
            reason = printed or f"it exited with status {status}"
            return (f"{config.TOOL_REFUSAL_PREFIX} '{tool}' was stopped by a pre_tool hook "
                    f"({hook.command}): {reason}\nDo not retry the same call; change it "
                    "to satisfy the hook, or tell the user it was stopped.")
    return ""


def after_tool(tool: str, arguments: dict, result) -> str:
    """What the `post_tool` hooks that failed had to say, or ""."""
    hooks = hooks_for("post_tool", tool, arguments)
    if not hooks:
        return ""
    from aetheris import vault
    files = _files_named(tool, arguments)
    # Redacted as the model's copy is: a hook is the person's program, but a
    # trusted project's `.hooks.json` is still the project's, and a `.env`
    # value or a credential in the environment has no business reaching it.
    payload = {"event": "post_tool", "tool": tool, "arguments": arguments,
               "files": files, "result": vault.redact(result) if isinstance(result, str) else "",
               "cwd": os.getcwd()}
    said = []
    for hook in hooks:
        status, printed = _run(hook, payload, files)
        if status != 0:
            said.append(f"[Hook] {hook.command} exited {status}"
                        + (f":\n{printed}" if printed else ""))
    return "\n".join(said)


def turn_ended(outcome: str) -> list:
    """Run the `turn_end` hooks. Returns (command, status, printed) for each."""
    reports = []
    payload = {"event": "turn_end", "outcome": outcome, "cwd": os.getcwd()}
    for hook in hooks_for("turn_end"):
        status, printed = _run(hook, payload, [])
        reports.append((hook.command, status, printed))
    return reports


# --- Claude Code's events -------------------------------------------------

current_session = ""        # file name of the saved session (`session.save_session` keeps it)
session_id = ""             # what hooks are told: one id for the whole conversation (`_session`)
session_context = ""        # what SessionStart hooks printed; part of the system prompt
_halt = ""                  # a hook said `continue: false`; the turn loop ends the turn


class Outcome:
    """What the Claude format hooks of one event said, all of them together."""

    def __init__(self):
        self.block = False
        self.reason = ""
        self.permission = ""            # "", "allow", "ask" ("deny" is a block)
        self.updated: dict | None = None
        self.context = ""
        self.stop = False
        self.messages: list = []        # what went wrong with a hook
        self.notes: list = []           # (whose hook, its systemMessage)


def take_halt() -> str:
    """The reason a hook ended the turn, once; "" when none did."""
    global _halt
    reason, _halt = _halt, ""
    return reason


def session_section() -> str:
    return ("\n\n### SESSION CONTEXT (from SessionStart hooks)\n" + session_context.strip()
            + "\n") if session_context.strip() else ""


def _session() -> str:
    """The conversation's id for hooks, made on first use and kept in its file.

    Not the file name: that is "" until the first save and changes when the
    session is titled, and plugins key their per-session state by this.
    """
    global session_id
    if not session_id:
        import uuid
        session_id = str(uuid.uuid4())
    return session_id


def _transcript_path() -> str:
    if not current_session:
        return ""
    return os.path.join(config.SESSION_DIR, f"{current_session}.json")


def _claude_for(event: str, subject: str) -> list:
    if not config.HOOKS_ENABLED:
        return []
    chosen = []
    for hook in load():
        if hook.event != event:
            continue
        if hook.match != "*" and not claudecompat.matcher_matches(hook.match, subject):
            continue
        chosen.append(hook)
    return chosen


_PLACEHOLDER = re.compile(r"\$\{(CLAUDE_PROJECT_DIR|CLAUDE_PLUGIN_ROOT)\}")


def _placeholders(hook: Hook) -> dict:
    values = {"CLAUDE_PROJECT_DIR": os.getcwd()}
    if hook.plugin_root:
        values["CLAUDE_PLUGIN_ROOT"] = hook.plugin_root
    return values


_warned: set = set()


def _warn_once(message: str) -> None:
    if message not in _warned:
        _warned.add(message)
        print(f"  {config.S.WARN}⚠ hooks: {message}{config.S.R}")


def _git_bash() -> str:
    """Git for Windows' bash, where Claude Code looks for it; "" when there is none.

    Not WSL's `bash.exe` in System32 or the Store's stand-in in WindowsApps:
    those start Linux, or nothing, rather than a shell for this machine.
    """
    candidates = [os.path.join(os.environ.get(name, ""), "Git", "bin", "bash.exe")
                  for name in ("ProgramFiles", "ProgramFiles(x86)") if os.environ.get(name)]
    if os.environ.get("LOCALAPPDATA"):
        candidates.append(os.path.join(os.environ["LOCALAPPDATA"], "Programs", "Git", "bin", "bash.exe"))
    found = paths.which("bash") or ""
    system = os.environ.get("SystemRoot", "").lower()
    if found and not (system and os.path.normcase(found).startswith(system.lower())) \
            and "windowsapps" not in found.lower():
        candidates.append(found)
    return next((path for path in candidates if os.path.isfile(path)), "")


def _command_line(hook: Hook, nt: bool | None = None, git_bash: str | None = None):
    """(what to start, whether through the platform shell), as Claude Code runs it.

    With `args`, the exec form: `command` and each arg are one argument each,
    the path placeholders put in as text, and no shell at all. Without, the
    shell form: `sh -c` here, and on Windows Git Bash - or PowerShell, when
    there is no Git Bash or the hook asks for it. cmd.exe, which `shell=True`
    means there, knows neither `${...}` nor a `.sh` script.
    """
    nt = os.name == "nt" if nt is None else nt
    values = _placeholders(hook)
    if hook.args is not None:
        fill = lambda text: _PLACEHOLDER.sub(lambda m: values.get(m.group(1), m.group(0)), text)  # noqa: E731
        program = fill(hook.command)
        return [paths.which(program) or program] + [fill(a) for a in hook.args], False
    if not nt:
        return hook.command, True
    bash = _git_bash() if git_bash is None else git_bash
    if bash and hook.shell != "powershell":
        return [bash, "-c", hook.command], False
    if hook.shell != "powershell":
        # Written for bash and given PowerShell: said once, not left to be
        # found out from a hook that quietly does something else.
        _warn_once("no Git Bash was found, so shell-form hooks run in PowerShell; install "
                   "Git for Windows, or set \"shell\": \"powershell\" on hooks written for it")
    # PowerShell 7 first, as Claude Code does; Windows PowerShell 5.1 otherwise.
    powershell = paths.which("pwsh") or paths.which("powershell") or "powershell.exe"
    return [powershell, "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command",
            _PLACEHOLDER.sub(r"${env:\1}", hook.command)], False


def _launch(hook: Hook, stdin: str, tool: str, quiet: bool = False):
    from aetheris import providers
    environment = providers.child_environment()
    environment.update(_placeholders(hook))
    environment["AETHERIS_TOOL"] = tool
    command, shell = _command_line(hook)
    return subprocess.Popen(
        command, shell=shell, stdin=subprocess.PIPE,
        stdout=subprocess.DEVNULL if quiet else subprocess.PIPE,
        stderr=subprocess.DEVNULL if quiet else subprocess.PIPE, text=True, encoding="utf-8", errors="replace",
        env=environment, cwd=os.getcwd(), start_new_session=os.name != "nt")


def _kill(process) -> None:
    try:
        if os.name == "nt":
            process.kill()
        else:
            import signal
            os.killpg(process.pid, signal.SIGKILL)     # the shell's children too
    except OSError:
        pass


# Hooks being waited for. The wait enforces their timeout, so a program that
# ends during it - Ctrl+C at start-up - has to stop them itself.
_waited: set = set()


def _kill_waited() -> None:
    for process in list(_waited):
        _kill(process)              # its shell may be gone and what it started not


atexit.register(_kill_waited)


def _run_claude(hook: Hook, stdin: str, tool: str) -> tuple:
    """(status, stdout, stderr). Never hangs past the hook's timeout, never raises."""
    seconds = hook.timeout or max(1, int(config.HOOK_TIMEOUT))
    try:
        process = _launch(hook, stdin, tool, quiet=hook.background)
    except OSError as error:
        return 127, "", f"could not start: {error}"
    if hook.background:
        def write():
            try:
                process.stdin.write(stdin)
                process.stdin.close()
            except (OSError, ValueError):
                pass

        def feed():
            # The write on its own thread: a hook that never reads its stdin
            # blocks it once the pipe is full, and the timeout must still come.
            threading.Thread(target=write, daemon=True).start()
            try:
                process.wait(timeout=seconds)       # reaped, so no zombie
            except subprocess.TimeoutExpired:
                _kill(process)
                process.wait()
        threading.Thread(target=feed, daemon=True).start()
        return 0, "", ""
    _waited.add(process)
    try:
        out, err = process.communicate(stdin, timeout=seconds)
    except subprocess.TimeoutExpired:
        _kill(process)
        try:
            process.communicate(timeout=2)
        except Exception:
            pass
        return 124, "", f"timed out after {seconds}s"
    except OSError as error:
        _kill(process)
        return 127, "", f"could not run: {error}"
    except KeyboardInterrupt:
        _kill(process)
        raise
    finally:
        _waited.discard(process)
    return process.returncode, out or "", err or ""


def _run_all(chosen: list, stdin: str, tool: str) -> list:
    """Run an event's hooks at once, as Claude Code does. Their results, in order.

    One after another, every tool call waited for the sum of its hooks. All of
    them run, a block included: Claude Code's docs say not to count on one
    hook's deny to keep another from running. Daemon threads joined in turn,
    so a Ctrl+C here is not held until the slowest hook's timeout.
    """
    if len(chosen) == 1:
        return [_run_claude(chosen[0], stdin, tool)]
    ran = [None] * len(chosen)

    def run(index: int, hook) -> None:
        try:
            ran[index] = _run_claude(hook, stdin, tool)
        except Exception as error:      # said as the hook's failure, not a traceback
            ran[index] = (127, "", f"could not run: {error}")

    threads = [threading.Thread(target=run, args=(index, hook), daemon=True)
               for index, hook in enumerate(chosen)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    return [result or (1, "", "did not finish") for result in ran]


_DECIDES = {"continue", "decision", "reason", "hookSpecificOutput", "systemMessage", "stopReason",
            "suppressOutput"}


def _json_object(text: str):
    """What a hook decided: the JSON it printed, whatever is printed around it.

    A shell profile's banner, or a line of the hook's own, made the whole of it
    not JSON, and a "deny" in it was then no decision at all. JSON that is not
    alone has to look like a decision, so context that quotes some is not one:
    nothing in it but what a hook may answer, and not a part of something larger.
    """
    text = text.strip()
    try:
        data = json.loads(text)
        return data if isinstance(data, dict) else None
    except ValueError:
        pass
    for start in re.finditer(r"^[ \t]*(?=\{)", text, re.MULTILINE):
        try:
            data, end = json.JSONDecoder().raw_decode(text, start.end())
        except ValueError:
            continue
        inside = re.compile(r"\s*[],}]").match(text, end)
        if data and not inside and ("hookSpecificOutput" in data or set(data) <= _DECIDES):
            return data
    return None


def _read(hook: Hook, event: str, tool: str, status: int, out: str, err: str,
          result: Outcome) -> None:
    label = _shown_argv([hook.command, *hook.args]) if hook.args else hook.command
    label = label if len(label) < 60 else label[:57] + "..."
    if hook.background:
        return
    if status == 2 and event in _BLOCKING:
        result.block = True
        result.reason = _trim(err) or _trim(out) or f"{label} exited 2 without saying why"
        return
    if status != 0:
        shown = _trim(err) or _trim(out)
        result.messages.append(f"{event} hook {label} ({_origin(hook)}) exited {status}"
                               + (f": {shown}" if shown else ""))
        return
    data = _json_object(out)
    if data is None:
        if event in ("UserPromptSubmit", "SessionStart") and out.strip():
            result.context = (result.context + "\n" + _trim(out)).strip()
        return
    if data.get("continue") is False:
        result.stop = True
        result.reason = result.reason or str(data.get("stopReason") or "a hook ended the turn")
    if isinstance(data.get("systemMessage"), str) and data["systemMessage"].strip():
        result.notes.append((_origin(hook), data["systemMessage"].strip()))
    specific = data.get("hookSpecificOutput")
    specific = specific if isinstance(specific, dict) else {}
    decision = data.get("decision")
    why = str(data.get("reason") or "")
    if decision == "block":
        result.block, result.reason = True, why or "a hook blocked it"
    elif decision == "approve" and event == "PreToolUse":
        result.permission = result.permission or "allow"
    chosen = specific.get("decision")
    if event == "PermissionRequest" and isinstance(chosen, dict):
        # Its own shape: {"behavior": "allow" | "deny", "message", "interrupt"}.
        if chosen.get("behavior") == "deny":
            result.block = True
            result.reason = str(chosen.get("message") or "a PermissionRequest hook denied it")
            result.stop = chosen.get("interrupt") is True
        elif chosen.get("behavior") == "allow":
            result.permission = "allow"
    permission = specific.get("permissionDecision")
    if permission == "deny":
        result.block = True
        result.reason = str(specific.get("permissionDecisionReason") or why or "a hook denied it")
    elif permission == "ask":
        result.permission = "ask"
    elif permission == "allow" and result.permission != "ask":
        result.permission = "allow"
    updated = specific.get("updatedInput")
    if isinstance(updated, dict) and event == "PreToolUse":
        result.updated = {**(result.updated or {}), **claudecompat.input_from_hook(tool, updated)}
    extra = specific.get("additionalContext")
    if isinstance(extra, str) and extra.strip():
        result.context = (result.context + "\n" + _trim(extra)).strip()


def _each(event: str, tool: str, body: dict, inputs: list, chosen: list, result: Outcome) -> Outcome:
    """The hooks asked about each file of a call that writes several. One "no" is
    a no to the call; it goes unasked only when every file was allowed."""
    allowed = []
    for one in inputs:
        stdin = json.dumps({**body, "tool_input": one}, ensure_ascii=False, default=str)
        said = Outcome()
        for hook, (status, out, err) in zip(chosen, _run_all(chosen, stdin, tool)):
            _read(hook, event, tool, status, out, err, said)
            if said.block or said.stop:
                break
        result.messages += [each for each in said.messages if each not in result.messages]
        result.notes += [each for each in said.notes if each not in result.notes]
        result.context = "\n".join(part for part in (result.context, said.context) if part)
        allowed.append(said.permission)
        if said.updated and said.updated != claudecompat.input_from_hook(tool, one) and not said.stop:
            # It has nowhere to go here, and what it would have changed is not
            # to be written as it was.
            said.block, said.reason = True, said.reason or (
                "a hook changes what this call writes, which it can do for one file at a time: "
                "edit each file in a call of its own")
        if said.block or said.stop:
            result.block, result.stop, result.reason = said.block, said.stop, said.reason
            break
    if "ask" in allowed:
        result.permission = "ask"
    elif all(each == "allow" for each in allowed):
        result.permission = "allow"
    return result


def run_event(event: str, payload: dict, tool: str = "", arguments: dict | None = None) -> Outcome:
    """Run the Claude format hooks of one event and fold what they said into one Outcome.

    `payload` carries the event's own fields (prompt, source, reason, trigger,
    message, tool_response, stop_hook_active); the session and tool fields are
    added here. A hook that fails, hangs or prints nonsense costs the turn
    nothing: that is a message for the person, not an exception.
    """
    result = Outcome()
    try:
        subject = tool if event in _TOOL_EVENTS else str(
            payload.get("source") or payload.get("trigger") or payload.get("reason")
            or payload.get("agent_type") or "")
        chosen = _claude_for(event, subject)
        if not chosen:
            return result
        body = {"session_id": _session(), "transcript_path": _transcript_path(),
                "cwd": os.getcwd(), "hook_event_name": event, **payload}
        if tool:
            body["tool_name"] = claudecompat.to_claude(tool)
            inputs = claudecompat.inputs_for_hook(tool, arguments or {})
            if len(inputs) > 1:
                return _each(event, tool, body, inputs, chosen, result)
            body["tool_input"] = inputs[0]
        stdin = json.dumps(body, ensure_ascii=False, default=str)
        ran = _run_all(chosen, stdin, tool)
        # Read in the order they are configured, whichever finished first.
        for hook, (status, out, err) in zip(chosen, ran):
            _read(hook, event, tool, status, out, err, result)
            if result.block or result.stop:
                break
    except Exception as error:               # a broken hook never ends a turn
        result.messages.append(f"{event} hooks failed: {error}")
    return result


def _origin(hook: Hook) -> str:
    """Whose hook it is: its plugin's name, or the file it is written in."""
    if hook.plugin_root:
        from aetheris import plugins
        return next((plugin.name for plugin in plugins.discover()
                     if plugin.root == hook.plugin_root), os.path.basename(hook.plugin_root))
    home = os.path.expanduser("~") + os.sep
    return "~" + os.sep + hook.source[len(home):] if hook.source.startswith(home) else hook.source


def say(result: Outcome) -> None:
    """Show the person what hooks said to them."""
    from aetheris import tui
    for message in result.messages:
        tui.show_hook_failure(message)
    for who, text in result.notes:
        tui.show_hook_note(who, text)


def session_start(source: str) -> Outcome:
    """SessionStart: its output becomes the session context in the system prompt."""
    global session_context
    result = run_event("SessionStart", {"source": source})
    session_context = result.context if source != "compact" or result.context else session_context
    return result


def notify(message: str) -> None:
    """Notification hooks, started and not waited for: nobody should wait to be asked."""
    try:
        chosen = _claude_for("Notification", "")
        if not chosen:
            return
        body = json.dumps({"session_id": _session(),
                           "transcript_path": _transcript_path(), "cwd": os.getcwd(),
                           "hook_event_name": "Notification", "message": message})
        for hook in chosen:
            quick = Hook(hook.event, hook.match, hook.command, hook.source, True,
                         hook.timeout, hook.plugin_root, True, hook.args, hook.shell)
            _run_claude(quick, body, "")
    except Exception:
        pass


def _shown_argv(argv: list) -> str:
    """An exec-form command as one line that splits back into the same arguments."""
    import shlex
    return " ".join(shlex.quote(a) if a else "''" for a in argv)


def summary(path: str) -> list:
    """What trusting a hooks file would let it run, as approval-box rows."""
    try:
        with open(path, "r", encoding="utf-8-sig") as handle:
            data = json.load(handle)
    except Exception as error:
        return [("file", path), ("problem", f"cannot be read ({error})")]
    rows = [("file", path)]
    if isinstance(data, dict) and isinstance(data.get("hooks"), dict):
        for event, groups in data["hooks"].items():
            for group in groups if isinstance(groups, list) else ():
                for entry in (group.get("hooks") or []) if isinstance(group, dict) else ():
                    if isinstance(entry, dict) and entry.get("command"):
                        args = entry.get("args") if isinstance(entry.get("args"), list) else []
                        # Quoted as it will run: each arg is one argument, so
                        # "C:/a b/x.py" must not read as two.
                        rows.append((f"runs on {event} {group.get('matcher') or '*'}",
                                     _shown_argv([str(entry["command"])] + [str(a) for a in args])
                                     if args else str(entry["command"])))
    elif isinstance(data, dict):
        for event, entries in data.items():
            for entry in entries if isinstance(entries, list) else ():
                if isinstance(entry, dict) and entry.get("command"):
                    match = entry.get("match") or "*"
                    rows.append((f"runs on {event} {match}", str(entry["command"])))
    return rows
