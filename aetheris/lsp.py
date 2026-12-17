"""Language servers that plugins declare, run the way Claude Code runs them.

A plugin from Claude Code's marketplace may declare a language server
(`lspServers`, read and validated by `plugins.lsp_servers`). With one running,
the model gets two things it otherwise lacks: the errors the server finds in a
file right after a tool wrote it, and a read-only `lsp` tool that looks a symbol
up through the server instead of searching text for it.

Servers start lazily - the first time a tool writes a file with one of the
server's extensions, or `lsp` is called on one - and talk JSON-RPC with
`Content-Length` framing over stdio. The binary is the person's to install; one
that is missing is said so in `/plugin`, and tried again on the next file.

Every wait here is bounded, so a slow or dead server costs a tool call an
error, never the turn.
"""

import atexit
import collections
import json
import os
import pathlib
import platform
import re
import shutil
import subprocess
import threading
import time
import urllib.parse
import urllib.request

from aetheris import paths

REQUEST_TIMEOUT_MS = 60000      # Claude Code's `requestTimeout` default
MAX_RESTARTS = 3                # `maxRestarts` when a plugin does not say
SHUTDOWN_SECONDS = 5.0          # on quit, when a plugin sets no `shutdownTimeout`

_PLACEHOLDER = re.compile(r"\$\{(CLAUDE_PLUGIN_ROOT|CLAUDE_PLUGIN_DATA|CLAUDE_PROJECT_DIR)\}")

CAPABILITIES = {
    "general": {"positionEncodings": ["utf-16"]},
    "textDocument": {
        "synchronization": {"didSave": True, "dynamicRegistration": False},
        "publishDiagnostics": {"relatedInformation": False},
        "definition": {"linkSupport": False},
        "references": {},
        "hover": {"contentFormat": ["markdown", "plaintext"]},
        "documentSymbol": {"hierarchicalDocumentSymbolSupport": True},
        "implementation": {"linkSupport": False},
        "callHierarchy": {},
    },
    "workspace": {"configuration": True, "workspaceFolders": True, "symbol": {}},
    # Servers then say when they are busy - rust-analyzer's cargo check - so a
    # write can wait for the diagnostics that come when the work ends.
    "window": {"workDoneProgress": True},
}
QUIET_SECONDS = 0.3             # after a publish, how long nothing more means done
SILENT_SECONDS = 1.0            # with no publish at all, how long nothing means nothing to say


class LSPError(Exception):
    pass


def uri(path: str) -> str:
    return pathlib.Path(os.path.abspath(path)).as_uri()


def path_of(file_uri: str) -> str:
    parsed = urllib.parse.urlparse(file_uri)
    return urllib.request.url2pathname(urllib.parse.unquote(parsed.path))


def _data_dir(plugin_name: str) -> str:
    folder = paths.state("plugin-data", paths.safe_name(plugin_name) or "plugin")
    os.makedirs(folder, exist_ok=True)
    return folder


def resolve(spec: dict, plugin_root: str, plugin_name: str, project: str) -> dict:
    """`spec` with Claude Code's three placeholders filled in where it fills them:
    `command`, `args`, `env` and `workspaceFolder`."""
    values = {"CLAUDE_PLUGIN_ROOT": plugin_root, "CLAUDE_PLUGIN_DATA": _data_dir(plugin_name),
              "CLAUDE_PROJECT_DIR": project}

    def fill(text):
        return _PLACEHOLDER.sub(lambda m: values[m.group(1)], text) if isinstance(text, str) else text

    out = dict(spec)
    out["command"] = fill(spec.get("command"))
    out["args"] = [fill(a) for a in spec.get("args") or []]
    out["env"] = {k: fill(v) for k, v in (spec.get("env") or {}).items()}
    if "workspaceFolder" in spec:
        out["workspaceFolder"] = fill(spec["workspaceFolder"])
    out["_exported"] = values
    return out


def _setting(settings, section):
    """The value at a dotted `section` of `settings`, or None."""
    if not section:
        return settings
    node = settings
    for part in str(section).split("."):
        if not isinstance(node, dict) or part not in node:
            return None
        node = node[part]
    return node


class Server:
    """One declared server, and the one process it runs as at a time."""

    def __init__(self, name: str, spec: dict, plugin_root: str, plugin_name: str, project: str):
        self.name = name
        self.plugin_name = plugin_name
        self.project = project
        self.spec = resolve(spec, plugin_root, plugin_name, project)
        folder = self.spec.get("workspaceFolder") or project
        self.folder = folder if os.path.isdir(folder) else project
        self.proc = None
        self.state = "idle"             # idle | starting | running | crashed | failed
        self.problem = ""
        self.restarts = 0
        self.log_tail = collections.deque(maxlen=20)
        self.diagnostics: dict = {}     # uri -> the latest list the server published
        self.seq = 0                    # publishes so far
        self.documents: dict = {}       # uri -> (version, text last sent)
        self._published: dict = {}      # uri -> seq of its latest publish
        self._changed = threading.Condition()
        self._pending: dict = {}
        self._next_id = 0
        self._ids = threading.Lock()
        self._write = threading.Lock()
        self._lock = threading.RLock()
        self._ready = threading.Event()
        self._stderr = None
        self._closing = False
        self._busy: set = set()         # `$/progress` tokens begun and not ended
        self._last_event = 0.0          # monotonic time of the last publish, progress or send

    # ---------------------------------------------------------------- timing

    def _ms(self, field: str, default):
        value = self.spec.get(field)
        return value if isinstance(value, int) and value > 0 else default

    def request_seconds(self) -> float:
        return self._ms("requestTimeout", REQUEST_TIMEOUT_MS) / 1000

    # ------------------------------------------------------------- lifecycle

    def ensure(self, wait: float | None = None) -> None:
        """Running when this returns, or LSPError saying why not. `wait` caps how
        long a server that is still starting is waited for; it goes on starting."""
        with self._lock:
            if self.state == "failed":
                raise LSPError(self.problem)
            alive = self.proc is not None and self.proc.poll() is None
            if alive and self.state == "starting":
                return self._wait_ready(wait)
            if alive and self.state == "running":
                return
            if self.proc is not None and not alive and self.state != "idle":
                # It ran and died. Claude Code's two switches decide whether
                # it gets another go.
                if (not self.spec.get("restartOnCrash", True)
                        or self.restarts >= self.spec.get("maxRestarts", MAX_RESTARTS)):
                    self.state = "failed"
                    self.problem = self.problem or f"{self.name} stopped and is not restarted"
                    raise LSPError(self.problem)
                self.restarts += 1
            self._start()
            self._wait_ready(wait)

    def _start(self) -> None:
        command = self.spec["command"]
        if not shutil.which(command):
            # Not "failed": installing the binary is the fix, and the next
            # file tries again, as in Claude Code.
            self.problem = f'Executable not found in $PATH: "{command}"'
            self.state = "idle"
            self.proc = None
            raise LSPError(self.problem)
        from aetheris import mcp_client, providers, sandbox
        env = providers.child_environment()
        env.update(self.spec.get("env") or {})
        env.update(self.spec["_exported"])
        kwargs = {}
        if platform.system() == "Windows":
            kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        else:
            kwargs["start_new_session"] = True     # Ctrl+C is for the app, not its servers
        try:
            # In the sandbox when it is on, as the linter it stands in for: a
            # server such as rust-analyzer runs the project's build scripts.
            proc = sandbox.popen(mcp_client.stdio_argv(command, self.spec.get("args") or []),
                                 env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                 stderr=subprocess.PIPE, cwd=self.folder, **kwargs)
        except OSError as error:            # sandbox.Unavailable among them

            self.problem = f"{self.name} could not start: {error}"
            self.state = "idle"
            raise LSPError(self.problem) from error
        self.proc, self.state, self.problem = proc, "starting", ""
        self._ready = threading.Event()
        self.documents.clear()
        self._stderr = threading.Thread(target=self._drain, args=(proc,), daemon=True)
        self._stderr.start()
        threading.Thread(target=self._read, args=(proc,), daemon=True).start()
        threading.Thread(target=self._handshake, args=(proc,), daemon=True).start()

    def _handshake(self, proc) -> None:
        params = {"processId": os.getpid(), "clientInfo": {"name": "aetheris"},
                  "rootUri": uri(self.folder), "rootPath": self.folder,
                  "workspaceFolders": [{"uri": uri(self.folder),
                                        "name": os.path.basename(self.folder) or self.folder}],
                  "initializationOptions": self.spec.get("initializationOptions"),
                  "capabilities": CAPABILITIES}
        startup = self._ms("startupTimeout", None)
        try:
            try:
                self._call("initialize", params, startup / 1000 if startup else None)
            except LSPError:
                if startup and proc is self.proc and proc.poll() is None:
                    # Set by the plugin, so the server is stopped, and a restart
                    # counts against maxRestarts like a crash.
                    self.problem = f"{self.name} did not start within {startup} ms"
                    self.state = "crashed"
                    self._kill(proc)
                raise
            self.notify("initialized", {})
            if "settings" in self.spec:
                self.notify("workspace/didChangeConfiguration", {"settings": self.spec["settings"]})
            if proc is self.proc:
                self.state = "running"
        except LSPError as error:
            if proc is self.proc and not self.problem:
                self.problem = f"{self.name} did not start: {error}"
        finally:
            self._ready.set()

    def _wait_ready(self, wait: float | None = None) -> None:
        startup = self._ms("startupTimeout", None)
        limit = startup / 1000 + 1 if startup else self.request_seconds()
        if not self._ready.wait(limit if wait is None else min(wait, limit)):
            raise LSPError(self.problem or f"{self.name} is still starting")
        if self.state != "running":
            raise LSPError(self.problem or f"{self.name} stopped while starting")

    def close(self, wait: float) -> None:
        """`shutdown`, `exit`, then the process is ended if it is still there."""
        proc = self.proc
        self._closing = True
        if proc is not None and proc.poll() is None:
            try:
                if self.state == "running":
                    self._call("shutdown", None, wait)
                self.notify("exit", None)
            except LSPError:
                pass
            try:
                proc.wait(wait)
            except subprocess.TimeoutExpired:
                self._kill(proc)
        self.state = "idle"
        self._closing = False

    @staticmethod
    def _kill(proc) -> None:
        if proc is None:
            return
        try:
            proc.terminate()
            proc.wait(1)
        except (OSError, subprocess.TimeoutExpired):
            try:
                proc.kill()
            except OSError:
                pass

    # -------------------------------------------------------------- messages

    def _send(self, message: dict) -> None:
        proc = self.proc
        if proc is None or proc.poll() is not None:
            raise LSPError(f"{self.name} is not running")
        body = json.dumps(message).encode("utf-8")
        try:
            with self._write:
                proc.stdin.write(b"Content-Length: %d\r\n\r\n" % len(body) + body)
                proc.stdin.flush()
        except (OSError, ValueError) as error:
            raise LSPError(f"{self.name} stopped: {error}") from error

    def notify(self, method: str, params) -> None:
        self._send({"jsonrpc": "2.0", "method": method, "params": params})

    def request(self, method: str, params, cancel=None):
        """The server's answer to `method`, waited for up to `requestTimeout`, or
        until `cancel` (a threading.Event) is set - then the server is told."""
        return self._call(method, params, self.request_seconds(), cancel)

    def _call(self, method: str, params, timeout, cancel=None):
        with self._ids:
            self._next_id += 1
            mid = self._next_id
            slot = {"done": threading.Event()}
            self._pending[mid] = slot
        try:
            self._send({"jsonrpc": "2.0", "id": mid, "method": method, "params": params})
        except LSPError:
            self._pending.pop(mid, None)
            raise
        deadline = None if timeout is None else time.monotonic() + timeout
        while not slot["done"].is_set():
            left = None if deadline is None else deadline - time.monotonic()
            if left is not None and left <= 0:
                self._pending.pop(mid, None)
                raise LSPError(f"{self.name} did not answer {method} within {timeout:g}s")
            if cancel is not None and cancel.is_set():
                self._pending.pop(mid, None)
                try:
                    self.notify("$/cancelRequest", {"id": mid})
                except LSPError:
                    pass
                raise LSPError(f"{method} was cancelled")
            slot["done"].wait(0.1 if cancel is not None else left)
        if "error" in slot:
            raise LSPError(f"{self.name}: {method} failed: {slot['error']}")
        return slot.get("result")

    def settle(self, file_uri: str, since: int, deadline: float) -> bool:
        """Wait, until `deadline` at most, for the server to finish reporting on
        `file_uri` after publish number `since`. Whether it published anything.

        Done when it published and then said nothing for QUIET_SECONDS with no
        work in progress - rust-analyzer publishes [] at once and its cargo
        check's errors a second later, inside `$/progress` - or said nothing at
        all for SILENT_SECONDS while idle."""
        with self._changed:
            while True:
                now = time.monotonic()
                published = self._published.get(file_uri, 0) > since
                if now >= deadline:
                    return published
                quiet = now - self._last_event
                if not self._busy and quiet >= (QUIET_SECONDS if published else SILENT_SECONDS):
                    return published
                self._changed.wait(min(deadline - now, 0.05))

    def _touched(self) -> None:
        with self._changed:
            self._last_event = time.monotonic()
            self._changed.notify_all()

    def _read(self, proc) -> None:
        stream = proc.stdout
        try:
            while True:
                length = None
                while True:
                    line = stream.readline()
                    if not line:
                        return
                    text = line.strip()
                    if not text:
                        if length is not None:
                            break
                        continue
                    if text.lower().startswith(b"content-length:"):
                        try:
                            length = int(text.split(b":", 1)[1])
                        except ValueError:
                            length = None
                    elif length is None:
                        # Not a header: a server that prints to stdout. Kept
                        # for /plugin, skipped until the next frame.
                        self.log_tail.append("(stdout) " + text.decode("utf-8", "replace")[:400])
                body = stream.read(length)
                if len(body) < length:
                    return
                try:
                    message = json.loads(body)
                except ValueError:
                    continue
                if isinstance(message, dict):
                    self._handle(message)
        except (OSError, ValueError):
            pass
        finally:
            self._ended(proc)

    def _drain(self, proc) -> None:
        try:
            for line in proc.stderr:
                self.log_tail.append(line.decode("utf-8", "replace").rstrip()[:400])
        except (OSError, ValueError):
            pass

    def _ended(self, proc) -> None:
        if proc is not self.proc:
            return
        self._busy.clear()
        for mid in list(self._pending):
            slot = self._pending.pop(mid, None)
            if slot is not None:
                slot["error"] = "the server exited"
                slot["done"].set()
        if not self._closing and self.state != "failed":
            self.state = "crashed"
            # What it printed on the way out is usually the reason: a missing
            # toolchain, a bad flag. Its stderr is read on another thread.
            if self._stderr is not None:
                self._stderr.join(0.5)
            try:
                code = proc.wait(0.5)
            except subprocess.TimeoutExpired:
                code = None
            said = next((line for line in reversed(self.log_tail)
                         if line.strip() and not line.startswith("(stdout)")), "")
            self.problem = (f"{self.name} exited" + (f" with code {code}" if code else "")
                            + (f": {said.strip()}" if said else ""))
        with self._changed:
            self._changed.notify_all()

    def _handle(self, message: dict) -> None:
        method = message.get("method")
        if method is None:
            slot = self._pending.pop(message.get("id"), None)
            if slot is not None:
                if "error" in message:
                    error = message["error"]
                    slot["error"] = error.get("message") if isinstance(error, dict) else error
                else:
                    slot["result"] = message.get("result")
                slot["done"].set()
            return
        params = message.get("params") or {}
        if "id" in message:
            self._answer(message["id"], method, params)
        elif method == "textDocument/publishDiagnostics":
            with self._changed:
                self.seq += 1
                self.diagnostics[params.get("uri")] = list(params.get("diagnostics") or [])
                self._published[params.get("uri")] = self.seq
                self._last_event = time.monotonic()
                self._changed.notify_all()
        elif method == "$/progress":
            value = params.get("value") if isinstance(params.get("value"), dict) else {}
            with self._changed:
                token = json.dumps(params.get("token"))
                if value.get("kind") == "begin":
                    self._busy.add(token)
                elif value.get("kind") == "end":
                    self._busy.discard(token)
                self._last_event = time.monotonic()
                self._changed.notify_all()
        elif method in ("window/logMessage", "window/showMessage"):
            self.log_tail.append(str(params.get("message", ""))[:400])

    def _answer(self, mid, method: str, params: dict) -> None:
        reply = {"jsonrpc": "2.0", "id": mid}
        if method == "workspace/configuration":
            settings = self.spec.get("settings")
            reply["result"] = [_setting(settings, item.get("section") if isinstance(item, dict)
                                        else None) for item in params.get("items") or []]
        elif (method in ("client/registerCapability", "client/unregisterCapability",
                         "window/workDoneProgress/create", "window/showMessageRequest")
              or method.endswith("/refresh")):
            # `*/refresh`: re-pull what we show. Nothing is shown here until it
            # is asked for, so there is nothing to refresh.
            reply["result"] = None
        else:
            reply["error"] = {"code": -32601, "message": f"{method} is not supported"}
        try:
            self._send(reply)
        except LSPError:
            pass


# ------------------------------------------------------------------ manager

_servers: dict = {}             # (plugin key, server name) -> Server
_servers_lock = threading.Lock()


def project_root() -> str:
    from aetheris import systemprompt
    return systemprompt._project_root()


def _claims() -> tuple[dict, list]:
    """(extension -> (plugin, server name, spec), conflicts), from trusted plugins
    in discovery order. The first plugin to claim an extension keeps it."""
    from aetheris import plugins
    claims, conflicts = {}, []
    for plugin in plugins.active():
        for name, spec in plugins.lsp_servers(plugin)[0].items():
            for ext in spec["extensionToLanguage"]:
                ext = ext.lower()
                if ext in claims:
                    first = claims[ext]
                    if (first[0].name, first[1]) != (plugin.name, name):
                        conflicts.append(f"{ext}: {plugin.name}/{name} is shadowed by "
                                         f"{first[0].name}/{first[1]}")
                    continue
                claims[ext] = (plugin, name, spec)
    return claims, conflicts


def configured() -> dict:
    """Extension -> (plugin name, server name, spec) for every server that may run."""
    return {ext: (plugin.name, name, spec) for ext, (plugin, name, spec) in _claims()[0].items()}


def conflicts() -> list:
    return _claims()[1]


def server_for(path: str):
    """The server that handles `path`'s extension, not started; None when none does."""
    claim = _claims()[0].get(os.path.splitext(path)[1].lower())
    if claim is None:
        return None
    plugin, name, spec = claim
    root = project_root()
    with _servers_lock:
        # A worktree sub-agent works with the worktree as the working
        # directory; its files get a server rooted there, which is let go
        # once the worktree is removed.
        for gone in [k for k, s in _servers.items() if not os.path.isdir(s.project)]:
            threading.Thread(target=_servers.pop(gone).close, args=(1,), daemon=True).start()
        key = (plugin.key, name, root)
        if key not in _servers:
            _servers[key] = Server(name, spec, plugin.root, plugin.name, root)
        return _servers[key]


def _language(server: Server, path: str) -> str:
    ext = os.path.splitext(path)[1].lower()
    return next((lang for key, lang in server.spec["extensionToLanguage"].items()
                 if key.lower() == ext), "")


def sync(path: str, wait: float | None = None) -> tuple:
    """Make the server's copy of `path` the one on disk: (server, uri, publishes before).

    Opened the first time, sent whole again whenever it changed - also when
    `run_cmd` or the person changed it, since every caller syncs first."""
    path = os.path.abspath(path)
    server = server_for(path)
    if server is None:
        ext = os.path.splitext(path)[1] or os.path.basename(path)
        raise LSPError(f"No language server handles {ext} files.")
    server.ensure(wait)
    try:
        with open(path, "r", encoding="utf-8", errors="replace", newline="") as handle:
            text = handle.read()
    except OSError as error:
        raise LSPError(f"Cannot read {path}: {error}") from error
    file_uri = uri(path)
    with server._lock:
        before = server.seq
        known = server.documents.get(file_uri)
        if known is None:
            server.notify("textDocument/didOpen", {"textDocument": {
                "uri": file_uri, "languageId": _language(server, path), "version": 1, "text": text}})
            # The file is on disk as sent: saved, as far as the server goes.
            # rust-analyzer runs cargo check on save, not on open.
            server.notify("textDocument/didSave", {"textDocument": {"uri": file_uri}})
            server.documents[file_uri] = (1, text)
            server._touched()
        elif known[1] != text:
            version = known[0] + 1
            server.notify("textDocument/didChange", {
                "textDocument": {"uri": file_uri, "version": version},
                "contentChanges": [{"text": text}]})
            server.notify("textDocument/didSave", {"textDocument": {"uri": file_uri}})
            server.documents[file_uri] = (version, text)
            server._touched()
    return server, file_uri, before


def _line(path: str, line: int) -> str:
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as handle:
            for number, text in enumerate(handle, 1):
                if number == line:
                    return text.rstrip("\r\n")
    except OSError:
        pass
    return ""


def position(path: str, line: int, character: int) -> dict:
    """1-based line and character, as an editor shows them, as an LSP position:
    0-based, the character counted in UTF-16 units."""
    line = max(1, int(line))
    before = _line(path, line)[:max(0, int(character) - 1)]
    return {"line": line - 1, "character": len(before.encode("utf-16-le")) // 2}


def status() -> list:
    """(plugin, server, extensions, state) for every declared server, for /plugin."""
    from aetheris import plugins
    rows = []
    for plugin in plugins.active():
        for name, spec in plugins.lsp_servers(plugin)[0].items():
            server = _servers.get((plugin.key, name, project_root()))
            if server is None or (server.state == "idle" and not server.problem):
                state = "not started"
            elif server.state == "running":
                state = "running"
            else:
                state = server.problem or server.state
            rows.append((plugin.name, name, " ".join(spec["extensionToLanguage"]), state))
    return rows


def shutdown() -> None:
    """Every running server asked to stop, all at once, each within its wait."""
    threads = []
    for server in list(_servers.values()):
        if server.proc is not None and server.proc.poll() is None:
            wait = server._ms("shutdownTimeout", None)
            thread = threading.Thread(target=server.close,
                                      args=(wait / 1000 if wait else SHUTDOWN_SECONDS,), daemon=True)
            thread.start()
            threads.append(thread)
    for thread in threads:
        thread.join()


atexit.register(shutdown)


# -------------------------------------------------------- after an edit

_SEVERITY = {1: "error", 2: "warning"}
# Writes whose server was still at work when the write stopped waiting:
# (server, path, uri, publishes before, baseline, document sent).
_late: list = []
_late_lock = threading.Lock()


def _key(item: dict) -> tuple:
    return (item.get("severity") or 1, str(item.get("code") or ""), str(item.get("source") or ""),
            str(item.get("message") or ""))


def _shown(path: str) -> str:
    """A path relative to the project when it is inside it."""
    root = project_root()
    path = os.path.abspath(path)
    try:
        inside = os.path.commonpath([path, root]) == root
    except ValueError:
        inside = False
    return os.path.relpath(path, root) if inside else path


def after_write(written: list) -> tuple:
    """(new diagnostics as text for the model, the paths a server checked).

    New, as in Claude Code: what the server reported for the file before the
    edit is the baseline, and only issues not in it are told. A path whose
    server is off for diagnostics, or will not start, is left to the linter.
    """
    from aetheris import config
    found, handled = [], []
    for path in written:
        # Never raises, as the linter does not: the write it follows has
        # happened, and must not come back as a failure.
        try:
            server = server_for(path)
            if server is None or not server.spec.get("diagnostics", True):
                continue
            wait = float(config.LSP_DIAGNOSTICS_WAIT)
            deadline = time.monotonic() + wait
            file_uri = uri(path)
            baseline = {_key(item) for item in server.diagnostics.get(file_uri, [])}
            known = server.documents.get(file_uri)
            try:
                # A server still starting is not waited on past what the write
                # waits for anyway; the linter takes the file this time.
                server, file_uri, before = sync(path, wait)
            except LSPError:
                continue
            handled.append(path)
            if known is not None and server.documents.get(file_uri) == known:
                continue                        # nothing sent, so nothing new to hear
            published = server.settle(file_uri, before, deadline)
            if server._busy or not published:
                # Still checking - rust-analyzer indexes before its first cargo
                # check. What it finds is told after the reply's calls (`late`).
                with _late_lock:
                    _late.append((server, path, file_uri, before, baseline,
                                  server.documents.get(file_uri)))
                continue
            new = _new(server, file_uri, baseline)
            if new:
                found.append((path, new))
        except Exception:
            continue
    return _report(found), handled


def _new(server, file_uri: str, baseline: set) -> list:
    return [item for item in server.diagnostics.get(file_uri, [])
            if (item.get("severity") or 1) in _SEVERITY and _key(item) not in baseline]


def late(wait: float) -> str:
    """New diagnostics for writes whose server had not finished when the write
    stopped waiting, waited for up to `wait` more in all; "" when none. Each
    write is told once. A file changed again since is left to that change."""
    with _late_lock:
        waiting, _late[:] = list(_late), []
    deadline = time.monotonic() + wait
    found = []
    for server, path, file_uri, before, baseline, sent in waiting:
        try:
            if server.documents.get(file_uri) != sent:
                continue
            server.settle(file_uri, before, deadline)
            new = _new(server, file_uri, baseline)
            if new:
                found.append((path, new))
        except Exception:
            continue
    return _report(found)


def _report(found: list) -> str:
    from aetheris import config
    if not found:
        return ""
    lines = []
    for path, items in found:
        for item in items:
            start = (item.get("range") or {}).get("start") or {}
            tail = " ".join(str(part) for part in (item.get("source"), item.get("code")) if part)
            lines.append(f"{_shown(path)}:{int(start.get('line', 0)) + 1}:"
                         f"{int(start.get('character', 0)) + 1}: "
                         f"{_SEVERITY[item.get('severity') or 1]}: {item.get('message', '')}"
                         + (f" [{tail}]" if tail else ""))
    text = "\n".join(lines)
    limit = max(200, int(config.LINT_OUTPUT_CHARS))
    if len(text) > limit:
        text = text[:limit] + "\n...[more diagnostics cut]"
    count = sum(len(items) for _, items in found)
    return (f"[Diagnostics] Found {count} new diagnostic issues in {len(found)} files. "
            "Fix them before going on:\n" + text)


# ------------------------------------------------------------- the lsp tool

OPERATIONS = {
    "goToDefinition": "textDocument/definition",
    "findReferences": "textDocument/references",
    "hover": "textDocument/hover",
    "documentSymbol": "textDocument/documentSymbol",
    "workspaceSymbol": "workspace/symbol",
    "goToImplementation": "textDocument/implementation",
    "prepareCallHierarchy": "textDocument/prepareCallHierarchy",
    "incomingCalls": "callHierarchy/incomingCalls",
    "outgoingCalls": "callHierarchy/outgoingCalls",
}
MAX_RESULTS = 50
MAX_HOVER_CHARS = 4000
_KINDS = ("File Module Namespace Package Class Method Property Field Constructor Enum "
          "Interface Function Variable Constant String Number Boolean Array Object Key Null "
          "EnumMember Struct Event Operator TypeParameter").split()


def _kind(number) -> str:
    return _KINDS[number - 1] if isinstance(number, int) and 0 < number <= len(_KINDS) else "Symbol"


def _place(file_uri: str, rng: dict) -> str:
    start = (rng or {}).get("start") or {}
    return f"{_shown(path_of(file_uri))}:{int(start.get('line', 0)) + 1}:{int(start.get('character', 0)) + 1}"


def _locations(result) -> list:
    """(uri, range) pairs from a Location, a list of them, or LocationLinks."""
    items = result if isinstance(result, list) else [result] if result else []
    out = []
    for item in items:
        if not isinstance(item, dict):
            continue
        if "targetUri" in item:
            out.append((item["targetUri"], item.get("targetSelectionRange") or item.get("targetRange")))
        elif "uri" in item:
            out.append((item["uri"], item.get("range")))
    return out


def _capped(lines: list) -> str:
    more = len(lines) - MAX_RESULTS
    return "\n".join(lines[:MAX_RESULTS] + ([f"... {more} more"] if more > 0 else []))


def _listing(pairs: list) -> str:
    lines = []
    root = project_root()
    for file_uri, rng in pairs:
        line = int(((rng or {}).get("start") or {}).get("line", 0)) + 1
        where = os.path.abspath(path_of(file_uri))
        try:
            inside = os.path.commonpath([where, root]) == root
        except ValueError:
            inside = False
        # Only the project's own lines: one from elsewhere would be a read
        # outside the project that nobody was asked about.
        source = _line(where, line).strip() if inside else ""
        lines.append(_place(file_uri, rng) + (f"\n  {source}" if source else ""))
    return _capped(lines)


def _hover_text(contents) -> str:
    if isinstance(contents, str):
        return contents
    if isinstance(contents, dict):
        return str(contents.get("value", ""))
    if isinstance(contents, list):
        return "\n\n".join(_hover_text(part) for part in contents)
    return ""


def _symbol_tree(symbols: list, depth: int = 0) -> list:
    lines = []
    for symbol in symbols or []:
        if not isinstance(symbol, dict):
            continue
        if "location" in symbol:            # SymbolInformation: a flat list
            rng = symbol["location"].get("range")
        else:
            rng = symbol.get("selectionRange") or symbol.get("range")
        line = int(((rng or {}).get("start") or {}).get("line", 0)) + 1
        lines.append(f"{'  ' * depth}{symbol.get('name', '?')} ({_kind(symbol.get('kind'))}) line {line}")
        lines += _symbol_tree(symbol.get("children"), depth + 1)
    return lines


def _items(items: list, key: str = "") -> str:
    lines = []
    for entry in items or []:
        item = entry.get(key) if key and isinstance(entry, dict) else entry
        if isinstance(item, dict):
            where = item.get("location") or item
            lines.append(f"{item.get('name', '?')} ({_kind(item.get('kind'))}) "
                         f"{_place(where.get('uri', ''), item.get('selectionRange') or where.get('range'))}")
    return _capped(lines)


def operate(operation: str, path: str, line: int, character: int, query: str = "",
            cancel=None) -> str:
    """What the `lsp` tool answers: the server's result, as text for the model."""
    if operation not in OPERATIONS:
        return f"[Error] Unknown operation '{operation}'. Use one of: {', '.join(OPERATIONS)}."
    if operation == "workspaceSymbol" and not query:
        return "[Error] workspaceSymbol needs a query: the name, or part of it, to search for."
    path = os.path.abspath(path)
    if not os.path.isfile(path):
        return f"[Error] No such file: {path}"
    try:
        server, file_uri, _ = sync(path)
        document = {"textDocument": {"uri": file_uri},
                    "position": position(path, line, character)}
        if operation == "workspaceSymbol":
            result = server.request("workspace/symbol", {"query": query}, cancel)
        elif operation == "documentSymbol":
            result = server.request(OPERATIONS[operation], {"textDocument": {"uri": file_uri}}, cancel)
        elif operation == "findReferences":
            result = server.request(OPERATIONS[operation],
                                    {**document, "context": {"includeDeclaration": True}}, cancel)
        elif operation in ("incomingCalls", "outgoingCalls"):
            prepared = server.request("textDocument/prepareCallHierarchy", document, cancel)
            if not prepared:
                return "[Found] No function or method at that position."
            result = server.request(OPERATIONS[operation], {"item": prepared[0]}, cancel)
        else:
            result = server.request(OPERATIONS[operation], document, cancel)
    except LSPError as error:
        return f"[Error] {error}"
    if operation == "hover":
        text = _hover_text((result or {}).get("contents")).strip()
        if len(text) > MAX_HOVER_CHARS:
            text = text[:MAX_HOVER_CHARS] + "\n...[cut]"
        return text or "[Found] Nothing to show at that position."
    if operation == "documentSymbol":
        text = _capped(_symbol_tree(result or []))
    elif operation in ("workspaceSymbol", "prepareCallHierarchy"):
        text = _items(result or [])
    elif operation == "incomingCalls":
        text = _items(result or [], "from")
    elif operation == "outgoingCalls":
        text = _items(result or [], "to")
    else:
        text = _listing(_locations(result))
    return text or f"[Found] {operation} found nothing at that position."
