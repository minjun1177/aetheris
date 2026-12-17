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

import collections
import json
import os
import pathlib
import platform
import re
import shutil
import subprocess
import threading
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
}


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
        self._closing = False

    # ---------------------------------------------------------------- timing

    def _ms(self, field: str, default):
        value = self.spec.get(field)
        return value if isinstance(value, int) and value > 0 else default

    def request_seconds(self) -> float:
        return self._ms("requestTimeout", REQUEST_TIMEOUT_MS) / 1000

    # ------------------------------------------------------------- lifecycle

    def ensure(self) -> None:
        """Running when this returns, or LSPError saying why not."""
        with self._lock:
            if self.state == "failed":
                raise LSPError(self.problem)
            alive = self.proc is not None and self.proc.poll() is None
            if alive and self.state == "starting":
                return self._wait_ready()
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
            self._wait_ready()

    def _start(self) -> None:
        command = self.spec["command"]
        if not shutil.which(command):
            # Not "failed": installing the binary is the fix, and the next
            # file tries again, as in Claude Code.
            self.problem = f'Executable not found in $PATH: "{command}"'
            self.state = "idle"
            self.proc = None
            raise LSPError(self.problem)
        from aetheris import mcp_client, providers
        env = providers.child_environment()
        env.update(self.spec.get("env") or {})
        env.update(self.spec["_exported"])
        kwargs = {}
        if platform.system() == "Windows":
            kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        else:
            kwargs["start_new_session"] = True     # Ctrl+C is for the app, not its servers
        try:
            proc = subprocess.Popen(mcp_client.stdio_argv(command, self.spec.get("args") or []),
                                    stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                    stderr=subprocess.PIPE, cwd=self.folder, env=env, **kwargs)
        except OSError as error:
            self.problem = f"{self.name} could not start: {error}"
            self.state = "idle"
            raise LSPError(self.problem) from error
        self.proc, self.state, self.problem = proc, "starting", ""
        self._ready = threading.Event()
        self.documents.clear()
        threading.Thread(target=self._read, args=(proc,), daemon=True).start()
        threading.Thread(target=self._drain, args=(proc,), daemon=True).start()
        threading.Thread(target=self._handshake, args=(proc,), daemon=True).start()

    def _handshake(self, proc) -> None:
        params = {"processId": os.getpid(), "clientInfo": {"name": "aetheris"},
                  "rootUri": uri(self.folder), "rootPath": self.folder,
                  "workspaceFolders": [{"uri": uri(self.folder),
                                        "name": os.path.basename(self.folder) or self.folder}],
                  "initializationOptions": self.spec.get("initializationOptions"),
                  "capabilities": CAPABILITIES}
        try:
            self._call("initialize", params, None)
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

    def _wait_ready(self) -> None:
        startup = self._ms("startupTimeout", None)
        limit = startup / 1000 if startup else self.request_seconds()
        if not self._ready.wait(limit):
            if startup:
                # Set by the plugin, so the server is stopped, and a restart
                # counts against maxRestarts like a crash.
                self.problem = f"{self.name} did not start within {startup} ms"
                self._kill(self.proc)
                self.state = "crashed"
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

    def request(self, method: str, params):
        """The server's answer to `method`, waited for up to `requestTimeout`."""
        return self._call(method, params, self.request_seconds())

    def _call(self, method: str, params, timeout):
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
        if not slot["done"].wait(timeout):
            self._pending.pop(mid, None)
            raise LSPError(f"{self.name} did not answer {method} within {timeout:g}s")
        if "error" in slot:
            raise LSPError(f"{self.name}: {method} failed: {slot['error']}")
        return slot.get("result")

    def published(self, file_uri: str, since: int, timeout: float) -> bool:
        """Whether diagnostics for `file_uri` arrive after publish number `since`."""
        with self._changed:
            return self._changed.wait_for(lambda: self._published.get(file_uri, 0) > since,
                                          timeout)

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
        for mid in list(self._pending):
            slot = self._pending.pop(mid, None)
            if slot is not None:
                slot["error"] = "the server exited"
                slot["done"].set()
        if not self._closing and self.state != "failed":
            self.state = "crashed"
            code = proc.poll()
            self.problem = f"{self.name} exited" + (f" with code {code}" if code else "")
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
                self._changed.notify_all()
        elif method in ("window/logMessage", "window/showMessage"):
            self.log_tail.append(str(params.get("message", ""))[:400])

    def _answer(self, mid, method: str, params: dict) -> None:
        reply = {"jsonrpc": "2.0", "id": mid}
        if method == "workspace/configuration":
            settings = self.spec.get("settings")
            reply["result"] = [_setting(settings, item.get("section") if isinstance(item, dict)
                                        else None) for item in params.get("items") or []]
        elif method in ("client/registerCapability", "client/unregisterCapability",
                        "window/workDoneProgress/create", "window/showMessageRequest"):
            reply["result"] = None
        else:
            reply["error"] = {"code": -32601, "message": f"{method} is not supported"}
        try:
            self._send(reply)
        except LSPError:
            pass
