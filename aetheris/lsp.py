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

Every wait a caller makes here is bounded and can be cancelled, so a slow or
dead server costs a tool call an error, never the turn. The server's own start
is not timed out unless the plugin sets `startupTimeout`, as in Claude Code.
"""

import atexit
import collections
import json
import os
import pathlib
import platform
import queue
import re
import signal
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


class _Outbox(queue.Queue):
    """What the writer thread sends to one process, and why it stopped, if it did."""
    broken = ""


def uri(path: str) -> str:
    return pathlib.Path(os.path.abspath(path)).as_uri()


def file_key(file_uri: str) -> str:
    """One name for a file however a uri spells it - `c%2B%2B` or `c++`,
    `C:` or `c%3A`: servers re-encode the uris they were sent."""
    return os.path.normcase(os.path.realpath(path_of(file_uri)))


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
        self._outbox = None             # what the writer thread sends, in order
        self._conn = (None, None)       # (process, its outbox), swapped as one
        self._paths: dict = {}          # key -> the file's path as the server named it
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

    def ensure(self, wait: float | None = None, cancel=None) -> None:
        """Running when this returns, or LSPError saying why not. `wait` caps how
        long a server that is still starting is waited for, and `cancel` (a
        threading.Event) stops the wait; either way it goes on starting."""
        with self._lock:
            if self.state == "failed":
                raise LSPError(self.problem)
            alive = self.proc is not None and self.proc.poll() is None
            if alive and self.state == "running":
                return
            if not (alive and self.state == "starting"):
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
        # Outside the lock: a write's zero wait must not queue behind an lsp
        # call that waits for the same server to come up.
        self._wait_ready(wait, cancel)

    def _start(self) -> None:
        command = self.spec["command"]
        if not paths.which(command):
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
                                 writable=[self.spec["_exported"]["CLAUDE_PLUGIN_DATA"]],
                                 env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                 stderr=subprocess.PIPE, cwd=self.folder, **kwargs)
        except OSError as error:            # sandbox.Unavailable among them
            self.problem = f"{self.name} could not start: {error}"
            self.state = "idle"
            raise LSPError(self.problem) from error
        # The queue before the process: a send that sees the new process must
        # not find the old one's queue.
        outbox = _Outbox()
        self._outbox = outbox
        self._conn = (proc, outbox)     # what `_send` reads: never one without the other
        self.proc, self.state, self.problem = proc, "starting", ""
        self._ready = threading.Event()
        self.documents.clear()
        threading.Thread(target=self._write_out, args=(proc, outbox), daemon=True).start()
        self._stderr = threading.Thread(target=self._drain, args=(proc,), daemon=True)
        self._stderr.start()
        threading.Thread(target=self._read, args=(proc, outbox), daemon=True).start()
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

    def _wait_ready(self, wait: float | None = None, cancel=None) -> None:
        # A caller's wait is bounded; the server's own start is not, unless the
        # plugin sets startupTimeout - Claude Code too "waits until the server
        # answers" - so a slow one is still there for the next call.
        startup = self._ms("startupTimeout", None)
        limit = startup / 1000 + 1 if startup else self.request_seconds()
        until = time.monotonic() + (limit if wait is None else min(wait, limit))
        while not self._ready.wait(max(0.0, min(0.1, until - time.monotonic()))):
            if cancel is not None and cancel.is_set():
                raise LSPError(f"{self.name} was still starting when the call was cancelled")
            if time.monotonic() >= until:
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
        """The process and, on POSIX, its group - started in a session of its
        own, so rust-analyzer's cargo check and proc-macro servers go with it."""
        if proc is None:
            return
        group = os.name == "posix" and isinstance(getattr(proc, "pid", None), int)

        def stop(signum, fallback) -> None:
            try:
                if group:
                    os.killpg(proc.pid, signum)
                    return
            except OSError:
                pass                        # not a group leader after all: the process alone
            try:
                fallback()
            except OSError:
                pass

        stop(signal.SIGTERM, proc.terminate)
        try:
            proc.wait(1)
        except subprocess.TimeoutExpired:
            stop(getattr(signal, "SIGKILL", signal.SIGTERM), proc.kill)

    # -------------------------------------------------------------- messages

    def _send(self, message: dict) -> None:
        """Queued for the writer thread, never written here: a server that is
        not reading - busy writing to us, or hung - must not block the caller,
        nor the reader thread answering one of its requests (a deadlock once
        both pipes are full)."""
        proc, outbox = self._conn
        if proc is None or proc.poll() is not None or outbox is None:
            raise LSPError(f"{self.name} is not running")
        if outbox.broken:
            raise LSPError(f"{self.name} stopped reading: {outbox.broken}")
        body = json.dumps(message).encode("utf-8")
        outbox.put(b"Content-Length: %d\r\n\r\n" % len(body) + body)

    def _write_out(self, proc, outbox) -> None:
        while True:
            data = outbox.get()
            if data is None:
                return
            try:
                proc.stdin.write(data)
                proc.stdin.flush()
            except (OSError, ValueError) as error:
                outbox.broken = str(error) or type(error).__name__
                # What was waiting on an answer will not get one: told now,
                # not at its timeout. Only if this is still the live process.
                if self._conn[1] is outbox:
                    for mid in list(self._pending):
                        slot = self._pending.pop(mid, None)
                        if slot is not None:
                            slot["error"] = f"the server stopped reading: {outbox.broken}"
                            slot["done"].set()
                return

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

    def settle(self, uris, since: int, deadline: float) -> bool:
        """Wait, until `deadline` at most, for the server to finish reporting on
        `uris` after publish number `since`. Whether it did.

        Finished when each was published and then nothing came for
        QUIET_SECONDS with no work in progress - rust-analyzer publishes [] at
        once and its cargo check's errors a second later, inside `$/progress` -
        or when, idle, it said nothing at all for SILENT_SECONDS."""
        keys = [file_key(u) for u in uris]
        with self._changed:
            while True:
                now = time.monotonic()
                quiet = now - self._last_event
                if not self._busy:
                    if all(self._published.get(k, 0) > since for k in keys):
                        if quiet >= QUIET_SECONDS:
                            return True
                    elif quiet >= SILENT_SECONDS:
                        return True
                if now >= deadline:
                    return False
                self._changed.wait(min(deadline - now, 0.05))

    def _touched(self) -> None:
        with self._changed:
            self._last_event = time.monotonic()
            self._changed.notify_all()

    def _read(self, proc, outbox) -> None:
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
            outbox.put(None)            # this process's writer ends with it, replaced or not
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
        # State and reason first, then the waiting calls: one woken by the exit
        # must find the server already marked as gone, not still "starting".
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
            # A reason already given - the startupTimeout that killed it - stays.
            self.problem = self.problem or (f"{self.name} exited" + (f" with code {code}" if code else "")
                                            + (f": {said.strip()}" if said else ""))
        for mid in list(self._pending):
            slot = self._pending.pop(mid, None)
            if slot is not None:
                slot["error"] = "the server exited"
                slot["done"].set()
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
        elif method == "textDocument/publishDiagnostics" and params.get("uri"):
            key = file_key(str(params["uri"]))
            with self._changed:
                self.seq += 1
                self.diagnostics[key] = list(params.get("diagnostics") or [])
                self._published[key] = self.seq
                self._paths[key] = path_of(str(params.get("uri") or ""))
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


OWN_FOLDER = ("Language servers don't open files in Aetheris's own folders, such as "
              "~/.aetheris or the sandbox's scratch folder, because they can run what is "
              "saved there. Read the file instead. Retrying won't help.")


def _within(path: str, folder: str) -> bool:
    try:
        path, folder = os.path.realpath(path), os.path.realpath(folder)
        return os.path.commonpath([path, folder]) == folder
    except (OSError, ValueError):
        return False


def _own_folder(path: str) -> bool:
    """Whether `path` is in a folder of the harness's own, as Claude Code keeps
    its servers out of its scratchpad: a server runs what is saved there."""
    from aetheris import sandbox
    folders = [paths.home(), getattr(sandbox, "_scratch", None) or ""]
    return any(folder and _within(path, folder) for folder in folders)


def _language(server: Server, path: str) -> str:
    ext = os.path.splitext(path)[1].lower()
    return next((lang for key, lang in server.spec["extensionToLanguage"].items()
                 if key.lower() == ext), "")


def sync(path: str, wait: float | None = None, cancel=None) -> tuple:
    """Make the server's copy of `path` the one on disk: (server, uri, publishes before).

    Opened the first time, sent whole again whenever it changed - also when
    `run_cmd` or the person changed it, since every caller syncs first."""
    path = os.path.abspath(path)
    if _own_folder(path):
        raise LSPError(OWN_FOLDER)
    server = server_for(path)
    if server is None:
        ext = os.path.splitext(path)[1] or os.path.basename(path)
        raise LSPError(f"No language server handles {ext} files.")
    server.ensure(wait, cancel)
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


def position(line: int, character: int) -> dict:
    """1-based line and character as an LSP position, as Claude Code sends them:
    less one each, the character in the server's own UTF-16 units - the units
    of the columns its diagnostics and locations give back."""
    return {"line": max(0, int(line) - 1), "character": max(0, int(character) - 1)}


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
    with _pending_lock:
        _pending.clear()            # a stopped server has nothing more to tell


atexit.register(shutdown)


# -------------------------------------------------------- after an edit
#
# As in Claude Code: a write is not held up for the server. What it finds is
# handed to the model before its next request - once the reply's tool calls
# have run, or before the person's next message - in every file whose
# diagnostics changed, the ones not edited marked "(elsewhere)".

_ICONS = {1: "✘", 2: "⚠", 3: "ℹ", 4: "★"}
TRIES = 3                       # deliveries a server still at work is waited for
# server -> {"before": publishes, "baseline": {uri: keys}, "edited": {path: uri}, "tries": n}
_pending: dict = {}
_pending_lock = threading.Lock()


def _key(item: dict) -> tuple:
    return (item.get("severity") or 1, str(item.get("code") or ""), str(item.get("source") or ""),
            str(item.get("message") or ""))


def after_write(written: list) -> list:
    """The written paths a language server takes; the linter takes the rest.

    Sends each to its server without waiting for it, and notes it for `late`.
    A server that cannot be started leaves its files to the linter. Never
    raises, as the linter does not: the write has happened."""
    from aetheris import config
    if config.SUBAGENT_DEPTH:
        # A sub-agent has no turn end of its own to be told at, and what is
        # pending belongs to the conversation the person watches: its files
        # keep the linter, in the tool's result, as before.
        return []
    handled = []
    for path in written:
        try:
            server = server_for(path)
            if server is None or not server.spec.get("diagnostics", True) or _own_folder(path):
                continue
            with _pending_lock:
                entry = _pending.get(server)
                if entry is None:
                    with server._changed:   # the reader thread adds files as it reads
                        baseline = {k: {_key(i) for i in items}
                                    for k, items in list(server.diagnostics.items())}
                    entry = _pending[server] = {"before": server.seq, "tries": 0,
                                                "baseline": baseline, "edited": {}}
                entry["edited"][os.path.abspath(path)] = uri(path)
            try:
                sync(path, 0)               # sent now when it runs; when it starts, by `late`
            except LSPError:
                if server.proc is None or server.proc.poll() is not None:
                    with _pending_lock:     # it cannot start: the linter's file
                        entry["edited"].pop(os.path.abspath(path), None)
                        if not entry["edited"]:
                            _pending.pop(server, None)
                    continue
            handled.append(path)
        except Exception:
            continue
    return handled


def late(wait: float) -> tuple:
    """(new diagnostics as text for the model, the one-line summary), or ("", "").

    Waits up to `wait` in all for servers still at work on what was written;
    one that has not finished is asked again next time, TRIES times at most.
    Each write is reported once."""
    with _pending_lock:
        entries = list(_pending.items())
        _pending.clear()
    deadline = time.monotonic() + wait
    found, again, unchecked = [], [], []
    gather = threading.Lock()

    def dead(server) -> bool:
        # The state first: a server that closed its output may not have been
        # reaped yet, and poll() then still says it runs.
        return (server.state in ("failed", "crashed") or server.proc is None
                or server.proc.poll() is not None)

    def collect(server, entry) -> None:
        try:
            try:
                for path in entry["edited"]:
                    sync(path, max(0.0, deadline - time.monotonic()))
                done = server.settle(entry["edited"].values(), entry["before"], deadline)
            except LSPError:
                done = False                # still starting at the deadline, or gone
            if not done:
                if dead(server):
                    with gather:
                        unchecked.extend(entry["edited"])
                    return
                entry["tries"] += 1
                if entry["tries"] < TRIES:
                    with gather:
                        again.append((server, entry))
                return
            edited = {file_key(u) for u in entry["edited"].values()}
            with server._changed:
                published = list(server._published.items())
            for key, seq in published:
                if seq <= entry["before"]:
                    continue
                old = entry["baseline"].get(key, set())
                new = [item for item in server.diagnostics.get(key, [])
                       if _key(item) not in old]
                if new:
                    with gather:
                        found.append((server._paths.get(key, key), key not in edited, new))
        except Exception:
            pass

    # Side by side: one server still starting must not use up another's wait.
    workers = [threading.Thread(target=collect, args=pair, daemon=True) for pair in entries]
    for worker in workers:
        worker.start()
    for worker in workers:
        worker.join(max(0.0, deadline - time.monotonic()) + 1.0)
    with _pending_lock:
        for server, entry in again:
            _pending.setdefault(server, entry)
    text, summary = _report(found)
    if unchecked:
        from aetheris import diagnostics
        linted = diagnostics.check(unchecked)
        if linted:
            text = f"{text}\n\n{linted}" if text else linted
            summary = summary or "the linter found problems (the language server could not run)"
    return text, summary


def _report(found: list) -> tuple:
    """Claude Code's wording and layout, so a model reads what it would read there."""
    from aetheris import config
    if not found:
        return "", ""
    blocks = []
    found = sorted(found, key=lambda entry: os.path.basename(entry[0]))
    for path, elsewhere, items in found:
        lines = [f"{os.path.basename(path)}{' (elsewhere)' if elsewhere else ''}:"]
        for item in items:
            start = (item.get("range") or {}).get("start") or {}
            code = f" [{item['code']}]" if item.get("code") not in (None, "") else ""
            source = f" ({item['source']})" if item.get("source") else ""
            lines.append(f"  {_ICONS.get(item.get('severity') or 1, '✘')} "
                         f"[Line {int(start.get('line', 0)) + 1}:{int(start.get('character', 0)) + 1}] "
                         f"{item.get('message', '')}{code}{source}")
        blocks.append("\n".join(lines))
    text = "\n\n".join(blocks)
    limit = max(200, int(config.LINT_OUTPUT_CHARS))
    if len(text) > limit:
        text = text[:limit] + "\n...[more diagnostics cut]"
    count = sum(len(items) for _, _, items in found)
    lead = ("The following diagnostic issues were detected. They are new, except that those "
            "in a file marked (elsewhere) may have been there before your edits, or your edits "
            "may have caused them:" if any(elsewhere for _, elsewhere, _ in found)
            else "The following new diagnostic issues were detected:")
    return (f"[Diagnostics] {lead}\n\n" + text,
            f"Found {count} new diagnostic issue{'s' if count != 1 else ''} in "
            f"{len(found)} file{'s' if len(found) != 1 else ''}")


# ------------------------------------------------------------- the lsp tool
#
# The answers are worded and laid out as Claude Code's LSP tool words them
# (observed against rust-analyzer), empty ones included: an empty answer says
# why it may be empty, so a model does not take "nothing" for "none".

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
EMPTY = {
    "goToDefinition": "No definition found. This may occur if the cursor is not on a symbol, "
                      "or if the definition is in an external library not indexed by the LSP server.",
    "findReferences": "No references found. This may occur if the cursor is not on a symbol, "
                      "if it has no usages, or if the LSP server has not fully indexed the workspace.",
    "hover": "No hover information available. This may occur if the cursor is not on a symbol, "
             "or if the LSP server has not fully indexed the file.",
    "documentSymbol": "No symbols found in document. This may occur if the file is empty, "
                      "or if the LSP server has not fully indexed the file.",
    "workspaceSymbol": "No symbols found in workspace. This may occur if the workspace is empty, "
                       "or if the LSP server has not finished indexing the project.",
    "goToImplementation": "No implementation found. This may occur if the cursor is not on a "
                          "symbol, if it has no implementation, or if the implementation is in "
                          "an external library not indexed by the LSP server.",
    "prepareCallHierarchy": "No call hierarchy item found at this position",
    "incomingCalls": "No incoming calls found. This may occur if nothing calls this function, "
                     "or if the LSP server has not fully indexed the workspace.",
    "outgoingCalls": "No outgoing calls found. This may occur if this function calls nothing, "
                     "or if the LSP server has not fully indexed the workspace.",
}
MAX_RESULTS = 100
MAX_HOVER_CHARS = 4000
_KINDS = ("File Module Namespace Package Class Method Property Field Constructor Enum "
          "Interface Function Variable Constant String Number Boolean Array Object Key Null "
          "EnumMember Struct Event Operator TypeParameter").split()


def _kind(number) -> str:
    return _KINDS[number - 1] if isinstance(number, int) and 0 < number <= len(_KINDS) else "Symbol"


def _rel(file_uri: str) -> str:
    """A path as Claude Code shows it: relative to the working directory when under it."""
    path = os.path.abspath(path_of(file_uri))
    return os.path.relpath(path) if _within(path, os.getcwd()) else path


def _start(rng) -> tuple:
    start = (rng or {}).get("start") or {}
    return int(start.get("line", 0)) + 1, int(start.get("character", 0)) + 1


def _plural(count: int, word: str) -> str:
    return f"{count} {word}{'' if count == 1 else 's'}"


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


def _git_ignored(uris) -> set:
    """The uris among `uris` whose files git ignores, asked of the project's git.

    Asked with paths relative to the repository, `/`-separated - git answers in
    the form it was asked in, and an absolute Windows path (8.3 short names,
    backslashes) would not come back comparable."""
    root = os.path.realpath(project_root())
    asked = {}
    for file_uri in uris:
        path = os.path.realpath(path_of(file_uri))
        if _within(path, root):
            asked[os.path.relpath(path, root).replace(os.sep, "/")] = file_uri
    from aetheris import git_ops
    argv, env = git_ops.command("check-ignore", "-z", "--stdin", cwd=root) if asked else (None, "")
    if not argv:
        return set()
    try:
        # -z and bytes: in text mode Windows turns "\n" into "\r\n" on the way
        # in, and git then asks about "x.gi\r", a file that is not there.
        done = subprocess.run(argv, cwd=root, env=env,
                              capture_output=True, timeout=5,
                              input="\0".join(asked).encode("utf-8") + b"\0")
    except (OSError, subprocess.TimeoutExpired):
        return set()
    if done.returncode not in (0, 1):           # not a repository, or git refused
        return set()
    said = done.stdout.decode("utf-8", "replace").split("\0")
    return {asked[name] for name in said if name in asked}


def _by_file(entries: list) -> list:
    """`entries` of (uri, line) grouped by file, as text blocks."""
    groups: dict = {}
    for file_uri, line in entries:
        groups.setdefault(_rel(file_uri), []).append(line)
    # Files by name, each one's lines in the server's order, as Claude Code lists them.
    return [f"{name}:\n" + "\n".join(f"  {line}" for line in lines)
            for name, lines in sorted(groups.items())]


def _capped(entries: list) -> tuple:
    more = len(entries) - MAX_RESULTS
    return entries[:MAX_RESULTS], (f"\n\n... {more} more" if more > 0 else "")


def _leave_out_ignored(entries: list) -> tuple:
    """(entries not in git-ignored files, the note to add, or the whole answer)."""
    ignored = _git_ignored({u for u, _ in entries})
    if not ignored:
        return entries, ""
    kept = [e for e in entries if e[0] not in ignored]
    left = len(entries) - len(kept)
    note = f"Left out: {_plural(left, 'result')} in files that git ignores."
    return kept, (f"{note} Nothing was found elsewhere." if not kept else f"\n\n{note}")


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
        detail = f" {symbol['detail']}" if symbol.get("detail") else ""
        lines.append(f"{'  ' * depth}{symbol.get('name', '?')} ({_kind(symbol.get('kind'))})"
                     f"{detail} - Line {_start(rng)[0]}")
        lines += _symbol_tree(symbol.get("children"), depth + 1)
    return lines


def _item_line(item: dict) -> str:
    return f"{item.get('name', '?')} ({_kind(item.get('kind'))}) - Line " \
           f"{_start(item.get('selectionRange') or item.get('range'))[0]}"


def _format(operation: str, result, line: int, character: int) -> str:
    if operation == "hover":
        text = _hover_text((result or {}).get("contents")).rstrip()
        if not text.strip():
            return EMPTY[operation]
        if len(text) > MAX_HOVER_CHARS:
            text = text[:MAX_HOVER_CHARS] + "\n...[cut]"
        return f"Hover info at {line}:{character}:\n\n{text}"
    if operation == "documentSymbol":
        lines = _symbol_tree(result or [])
        return "Document symbols:\n" + "\n".join(lines) if lines else EMPTY[operation]
    if operation in ("goToDefinition", "goToImplementation"):
        places = [f"{_rel(u)}:{':'.join(map(str, _start(r)))}" for u, r in _locations(result)]
        if not places:
            return EMPTY[operation]
        verb, noun = (("Defined", "definition") if operation == "goToDefinition"
                      else ("Implemented", "implementation"))
        if len(places) == 1:
            return f"{verb} in {places[0]}"
        return f"Found {_plural(len(places), noun)}:\n" + "\n".join(f"  {p}" for p in places)
    if operation == "findReferences":
        entries = [(u, "Line " + ":".join(map(str, _start(r)))) for u, r in _locations(result)]
        entries, note = _leave_out_ignored(entries)
        if not entries:
            return note or EMPTY[operation]
        shown, more = _capped(entries)
        files = len({u for u, _ in entries})
        return (f"Found {_plural(len(entries), 'reference')} across {_plural(files, 'file')}:\n\n"
                + "\n\n".join(_by_file(shown)) + more + note)
    if operation == "workspaceSymbol":
        entries = []
        for symbol in result or []:
            if not isinstance(symbol, dict):
                continue
            where = symbol.get("location") or {}
            container = f" in {symbol['containerName']}" if symbol.get("containerName") else ""
            entries.append((where.get("uri", ""), f"{symbol.get('name', '?')} "
                            f"({_kind(symbol.get('kind'))}) - Line {_start(where.get('range'))[0]}"
                            f"{container}"))
        entries, note = _leave_out_ignored(entries)
        if not entries:
            return note or EMPTY[operation]
        shown, more = _capped(entries)
        return (f"Found {_plural(len(entries), 'symbol')} in workspace:\n\n"
                + "\n\n".join(_by_file(shown)) + more + note)
    if operation == "prepareCallHierarchy":
        items = [i for i in result or [] if isinstance(i, dict)]
        if not items:
            return EMPTY[operation]
        lines = [f"{i.get('name', '?')} ({_kind(i.get('kind'))}) - {_rel(i.get('uri', ''))}:"
                 f"{_start(i.get('selectionRange') or i.get('range'))[0]}"
                 + (f" [{i['detail']}]" if i.get("detail") else "") for i in items]
        if len(lines) == 1:
            return f"Call hierarchy item: {lines[0]}"
        return f"Found {_plural(len(lines), 'call hierarchy item')}:\n" + "\n".join(
            f"  {line}" for line in lines)
    # incomingCalls / outgoingCalls
    key, label, sites = (("from", "incoming call", "calls at") if operation == "incomingCalls"
                         else ("to", "outgoing call", "called from"))
    entries = []
    for call in result or []:
        item = call.get(key) if isinstance(call, dict) else None
        if not isinstance(item, dict):
            continue
        at = ", ".join(":".join(map(str, _start(r))) for r in call.get("fromRanges") or [])
        entries.append((item.get("uri", ""), _item_line(item) + (f" [{sites}: {at}]" if at else "")))
    if not entries:
        return EMPTY[operation]
    shown, more = _capped(entries)
    return f"Found {_plural(len(entries), label)}:\n\n" + "\n\n".join(_by_file(shown)) + more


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
        server, file_uri, _ = sync(path, cancel=cancel)
        document = {"textDocument": {"uri": file_uri},
                    "position": position(line, character)}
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
                return EMPTY["prepareCallHierarchy"]
            result = server.request(OPERATIONS[operation], {"item": prepared[0]}, cancel)
        else:
            result = server.request(OPERATIONS[operation], document, cancel)
    except LSPError as error:
        return f"[Error] {error}"
    return _format(operation, result, line, character)
