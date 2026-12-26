"""MCP (Model Context Protocol) client: attach external tool servers.

A server is declared in `.mcp.json` next to the app (or `~/.aetheris/mcp.json`
for personal ones):

    {
      "mcpServers": {
        "filesystem": {
          "command": "npx",
          "args": ["-y", "@modelcontextprotocol/server-filesystem", "D:/work"]
        },
        "github": {
          "url": "https://api.githubcopilot.com/mcp/",
          "headers": {"Authorization": "Bearer ${GITHUB_TOKEN}"}
        }
      }
    }

At startup every enabled server is connected, its tool list is fetched and
merged into the system prompt as `mcp__<server>__<tool>`, and calls are routed
back through `dispatch_tool`. Three transports are supported: `stdio` (a local
subprocess speaking newline-delimited JSON-RPC), `http` (streamable HTTP), and
`sse` (the deprecated 2024-11-05 HTTP+SSE transport).

MCP is plain JSON-RPC 2.0, so this is a self-contained implementation rather
than a dependency on the official SDK - it keeps the harness installable with
nothing but the stdlib, and keeps the call path synchronous like every other
tool in `tools.py`.

Stdlib only at module level on purpose: `aetheris.MCPServer` is this module
used as a library, and it must load without the harness. Settings are read
lazily through `_cfg()`.
"""

import atexit
import itertools
import json
import os
import platform
import queue
import re
import signal
import subprocess
import threading
import time
from collections import deque

from aetheris import paths
from aetheris import shell_session
from aetheris import trust
from aetheris.sse import iter_sse


PROTOCOL_VERSION = "2025-06-18"
CLIENT_INFO = {"name": "aetheris", "version": "1.0.0"}

TOOL_PREFIX = "mcp__"
PROJECT_CONFIG_FILES = (".mcp.json", "mcp.json")
USER_CONFIG_FILE = paths.state("mcp.json")

STDERR_KEEP_LINES = 60
# A server that refuses a connection says why in its body, and an auth failure
# says which token and where to get one. Cutting that to 200 characters removed
# the half worth reading - the same trap `providers._error_detail` exists for.
ERROR_DETAIL_CHARS = 2000
LIST_PAGE_LIMIT = 20            # pagination safety valve for tools/resources/prompts
DESC_MAX_LENGTH = 500           # per tool description, in the system prompt
PARAM_DESC_MAX_LENGTH = 260
INSTRUCTIONS_MAX_LENGTH = 1200


class MCPAuthRequired(Exception):
    """A 401 that no stored token could answer: `/mcp login` is needed."""

    def __init__(self, www_authenticate: str = ""):
        super().__init__("the server needs an OAuth login")
        self.www_authenticate = www_authenticate


def short_error(text: str) -> str:
    """A failure in a few words - `401`, `timeout` - for start-up and the overview.

    A server's error page belongs in `/mcp <name>` (`readable_error`), not on
    every screen.
    """
    text = str(text or "").strip()
    needs = re.match(r"needs (.+?) - run (/mcp login \S+)$", text)
    if needs:
        what = "401" if needs.group(1) == "a login" else f"needs {needs.group(1)}"
        return f"{what} · {needs.group(2)}"
    code = re.match(r"HTTP (\d{3})\b", text)
    if code:
        return code.group(1)
    if re.search(r"Max retries exceeded|NameResolution|Connection refused|Failed to establish", text):
        return "unreachable"
    if re.search(r"timed out|Timeout", text):
        return "timeout"
    line = text.splitlines()[0] if text else ""
    return line if len(line) <= 80 else line[:79] + "…"


def readable_error(text: str) -> str:
    """The whole reason, with an HTML error page read as its text."""
    import html
    text = str(text or "")
    # An error page, not any text with angle brackets: a traceback's
    # `File "<stdin>", line 1, in <module>` is not markup.
    if re.search(r"(?i)<!doctype|<html|<body|</[a-z]", text):
        text = re.sub(r"(?is)<(script|style)\b.*?</\1\s*>", " ", text)
        text = re.sub(r"(?s)<[^>]*>", " ", text)
        text = html.unescape(text).replace("\xa0", " ")
        text = "\n".join(" ".join(line.split()) for line in text.splitlines())
        text = re.sub(r"\n{2,}", "\n", text)
    return text.strip()


class MCPError(Exception):
    """A server was unreachable, spoke badly, or answered with a JSON-RPC error."""


def _cfg(name: str):
    """Read a setting from `config`, imported late so this module loads without it."""
    from aetheris import config
    return getattr(config, name)


def _slug(text: str) -> str:
    return re.sub(r"[^A-Za-z0-9_-]+", "-", str(text)).strip("-") or "server"


_ENV_PATTERN = re.compile(r"\$\{(?:env:)?([A-Za-z_][A-Za-z0-9_]*)\}")
# Keys typed in at `/mcp login`, filled in only when connecting so they never
# sit in `server.spec`, which /mcp and the trust prompt show.
_USER_PATTERN = re.compile(r"\$\{user_config\.([A-Za-z_][A-Za-z0-9_]*)\}")


_PLUGIN_ROOT = re.compile(r"\$\{(CLAUDE_PLUGIN_ROOT)\}")


def _expand(value, lookup=os.environ.get, pattern=_ENV_PATTERN):
    """Substitute ${VAR} / ${env:VAR} from the environment, recursively."""
    if isinstance(value, str):
        return pattern.sub(lambda m: lookup(m.group(1), m.group(0)), value)
    if isinstance(value, list):
        return [_expand(v, lookup, pattern) for v in value]
    if isinstance(value, dict):
        return {k: _expand(v, lookup, pattern) for k, v in value.items()}
    return value


def user_config_names(spec) -> list[str]:
    """The ${user_config.NAME} names a server entry asks for, first use first.

    Found by the same walk that fills them in, so a name is asked for exactly
    where it will be used - not, say, in a key of `headers`, which is never filled.
    """
    found = []
    _expand(spec, lambda name, as_is: found.append(name) or as_is, _USER_PATTERN)
    return list(dict.fromkeys(found))


# ---------------------------------------------------------------------------
# server-side event stream
# ---------------------------------------------------------------------------

# ---------------------------------------------------------------------------
# transports
# ---------------------------------------------------------------------------

def stdio_argv(command: str, args: list) -> list[str]:
    """The argv that starts a stdio server - an MCP server or a language server."""
    resolved = paths.which(command) or command
    argv = [resolved] + [str(a) for a in args]
    # CreateProcess cannot run .cmd/.bat directly, and npx/uvx are exactly
    # that on Windows - the single most common way an MCP server fails to
    # start there.
    if platform.system() == "Windows" and resolved.lower().endswith((".cmd", ".bat")):
        argv = ["cmd", "/c"] + argv
    return argv


# Every stdio transport whose process may be running, whoever still knows of it:
# a failed or cancelled connect drops its transport and closes it beside, on a
# thread that ends with the program. `shutdown` waits for these.
_running: set = set()


class StdioTransport:
    """A local subprocess exchanging newline-delimited JSON-RPC on stdin/stdout."""

    kind = "stdio"

    def __init__(self, spec: dict):
        self.command = str(spec.get("command") or "")
        self.args = [str(a) for a in (spec.get("args") or [])]
        self.env = spec.get("env") or {}
        self.cwd = spec.get("cwd") or None
        self.proc = None
        self.stderr_tail = deque(maxlen=STDERR_KEEP_LINES)
        self._on_message = None
        self.on_exit = None                 # called once stdout closes; see MCPServer._exited
        self._close_lock = threading.Lock()
        self.closed = False                 # for good: a start() after it starts nothing
        self._readers = []
        self._write_lock = threading.Lock()

    @property
    def description(self) -> str:
        return " ".join([self.command] + self.args)

    def _argv(self) -> list[str]:
        return stdio_argv(self.command, self.args)

    def start(self, on_message) -> None:
        if not self.command:
            raise MCPError("no 'command' given for a stdio server")
        self._on_message = on_message

        env = paths.command_environment(dict(os.environ))
        env.update({str(k): str(v) for k, v in self.env.items()})
        env.setdefault("PYTHONIOENCODING", "utf-8")

        kwargs = {}
        if platform.system() == "Windows":
            kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        else:
            # Out of the terminal's process group: Ctrl+C there is meant for
            # the app, and it used to kill every server that exits on SIGINT
            # while `/mcp` went on calling them connected.
            kwargs["start_new_session"] = True

        _running.add(self)          # before there is a process: a shutdown now waits for it
        with self._close_lock:
            try:
                if self.closed:
                    raise MCPError("closed before it started")
                self.proc = subprocess.Popen(
                    self._argv(),
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    bufsize=1,
                    cwd=self.cwd,
                    env=env,
                    **kwargs,
                )
            except MCPError:
                raise
            except FileNotFoundError:
                raise MCPError(f"command not found: {self.command}")
            except Exception as e:
                raise MCPError(f"failed to start '{self.command}': {e}")
            finally:
                if self.proc is None:
                    _running.discard(self)
            self._readers = [
                threading.Thread(target=self._read_stdout, args=(self.proc.stdout,), daemon=True),
                threading.Thread(target=self._read_stderr, args=(self.proc.stderr,), daemon=True)]
            for reader in self._readers:
                reader.start()

    def _read_stdout(self, stream) -> None:
        try:
            for line in stream:
                line = line.strip()
                if not line:
                    continue
                try:
                    message = json.loads(line)
                except json.JSONDecodeError:
                    # Servers that print banners to stdout are non-conformant but
                    # common; keep the noise for diagnostics instead of crashing.
                    self.stderr_tail.append(f"(stdout) {line[:400]}")
                    continue
                if self._on_message:
                    try:
                        self._on_message(message)
                    except Exception:
                        pass
        except Exception:
            pass
        if self.on_exit:
            try:
                self.on_exit()
            except Exception:
                pass

    def _read_stderr(self, stream) -> None:
        try:
            for line in stream:
                line = line.rstrip()
                if line:
                    self.stderr_tail.append(line[:400])
        except Exception:
            pass

    def alive(self) -> bool:
        return self.proc is not None and self.proc.poll() is None

    def send(self, message: dict) -> None:
        if not self.alive():
            tail = "; ".join(list(self.stderr_tail)[-3:])
            raise MCPError(f"server process is not running{f' - {tail}' if tail else ''}")
        payload = json.dumps(message, ensure_ascii=False) + "\n"
        with self._write_lock:
            try:
                self.proc.stdin.write(payload)
                self.proc.stdin.flush()
            except Exception as e:
                raise MCPError(f"failed to write to server: {e}")

    def close(self) -> None:
        # A cancel and the connect it cancels both close the same transport. The
        # second waits for the first: returning while the server was still being
        # stopped told `shutdown` it was done, and the program ended too soon.
        self.closed = True
        with self._close_lock:
            try:
                self._close()
            finally:
                _running.discard(self)

    def _close(self) -> None:
        proc, self.proc = self.proc, None
        if proc is None:
            return
        try:
            if proc.stdin and not proc.stdin.closed:
                proc.stdin.close()
        except Exception:
            pass
        try:
            proc.wait(timeout=3)
        except Exception:
            try:
                shell_session.kill_process_tree(proc)   # what `sh -c` or `npx` started too
                # Reaped, not just signalled. Without this the child stays a
                # zombie for the life of the harness, and `/mcp reload` on a
                # server that will not exit leaves one behind every time.
                proc.wait(timeout=3)
            except Exception:
                pass
        # The reader threads are gone with the process; their pipes are not, and
        # a session that reloads its servers a few times runs the file
        # descriptors down. A reader still there means a child of the server
        # outlived it and holds the pipe: closing it then waits for that child.
        if self._reading(0.5):
            if os.name != "nt":
                try:
                    os.killpg(proc.pid, signal.SIGKILL)     # its session; see `start`
                except OSError:
                    pass
            if self._reading(1):
                return              # a pipe left open, rather than an exit that hangs
        for stream in (proc.stdout, proc.stderr):
            try:
                if stream is not None and not stream.closed:
                    stream.close()
            except Exception:
                pass


    def _reading(self, seconds: float) -> bool:
        """Whether a reader thread is still going after `seconds`."""
        deadline = time.monotonic() + seconds
        others = [each for each in self._readers if each is not threading.current_thread()]
        for reader in others:
            reader.join(max(0, deadline - time.monotonic()))
        return any(reader.is_alive() for reader in others)


def _login_offered(transport) -> bool:
    """Whether a server that let this machine in without a login still has one.

    Some (Google's) answer `initialize` and `tools/list` to anyone and refuse
    each call with a 401, so "connected" with a full tool list says nothing
    about being signed in. One that publishes OAuth protected resource
    metadata (RFC 9728) and has no login here, no credential-looking header
    and no query string (where some put a key) is signed out.

    Never what fails a connect: any trouble here is "not known to be signed
    out", and each probe waits a few seconds at most.
    """
    from urllib.parse import urlsplit
    from aetheris import mcp_oauth
    try:
        if any(word in name.lower() for name in transport.headers
               for word in ("auth", "key", "token")) \
                or urlsplit(transport.url).query \
                or mcp_oauth.has_login(transport.url):
            return False
        for url in mcp_oauth.resource_metadata_urls(transport.url, {}):
            if (mcp_oauth._get_json(url, timeout=3.0) or {}).get("authorization_servers"):
                return True
    except Exception:
        pass
    return False


class HTTPTransport:
    """Streamable HTTP: every message is POSTed; replies arrive inline or as SSE."""

    kind = "http"

    def __init__(self, spec: dict):
        self.url = str(spec.get("url") or "")
        self.headers = {str(k): str(v) for k, v in (spec.get("headers") or {}).items()}
        self.session_id = ""
        self.protocol_version = ""
        self._session = None
        self._on_message = None

    @property
    def description(self) -> str:
        return self.url

    def start(self, on_message) -> None:
        if not self.url:
            raise MCPError("no 'url' given for an http server")
        try:
            import requests
        except ImportError:
            raise MCPError("the 'requests' package is required for http transports")
        self._on_message = on_message
        self._session = requests.Session()

    def _request_headers(self) -> dict:
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            # An SSE reply is read straight off the raw stream, so it must not
            # arrive compressed.
            "Accept-Encoding": "identity",
        }
        headers.update(self.headers)
        if not any(k.lower() == "authorization" for k in self.headers):
            from aetheris import mcp_oauth
            # Never over plain http to another machine: anyone on the way reads it.
            token = mcp_oauth.access_token(self.url) if mcp_oauth._secure(self.url) else ""
            if token:
                headers["Authorization"] = f"Bearer {token}"
        if self.session_id:
            headers["Mcp-Session-Id"] = self.session_id
        if self.protocol_version:
            headers["MCP-Protocol-Version"] = self.protocol_version
        return headers

    def alive(self) -> bool:
        return self._session is not None

    def send(self, message: dict, _retried: bool = False) -> None:
        if self._session is None:
            raise MCPError("transport is closed")
        timeout = _cfg("MCP_HTTP_TIMEOUT")
        try:
            response = self._session.post(
                self.url,
                data=json.dumps(message, ensure_ascii=False).encode("utf-8"),
                headers=self._request_headers(),
                timeout=timeout,
                stream=True,
            )
        except Exception as e:
            raise MCPError(f"HTTP request failed: {e}")

        session_id = response.headers.get("Mcp-Session-Id") or response.headers.get("mcp-session-id")
        if session_id:
            self.session_id = session_id

        if response.status_code == 401 and not any(
                k.lower() == "authorization" for k in self.headers):
            challenge = response.headers.get("WWW-Authenticate", "")
            response.close()
            from aetheris import mcp_oauth
            # An expired or revoked token: one refresh, one retry, then a login.
            if not _retried and mcp_oauth.has_login(self.url) and mcp_oauth.refresh(self.url):
                return self.send(message, _retried=True)
            raise MCPAuthRequired(challenge)

        if response.status_code >= 400:
            body = (response.text or "").strip()[:ERROR_DETAIL_CHARS]
            raise MCPError(f"HTTP {response.status_code}{f' - {body}' if body else ''}")

        # Closed either way: these are streamed responses, so the connection is
        # held until the body is released. One per JSON-RPC message, and a tool
        # loop sends a great many.
        try:
            content_type = (response.headers.get("Content-Type") or "").lower()
            if "text/event-stream" in content_type:
                for _event, data in iter_sse(response):
                    if not data.strip():
                        continue
                    try:
                        self._deliver(json.loads(data))
                    except json.JSONDecodeError:
                        continue
                return

            body = response.content
            if not body:
                return          # 202 Accepted: the reply to a notification
            try:
                self._deliver(json.loads(body.decode("utf-8", "replace")))
            except json.JSONDecodeError:
                raise MCPError("server returned a non-JSON body")
        finally:
            try:
                response.close()
            except Exception:
                pass

    def _deliver(self, message) -> None:
        if self._on_message:
            self._on_message(message)

    def close(self) -> None:
        if self._session is None:
            return
        # Best effort: tell the server the session is over, then drop it.
        if self.session_id:
            try:
                self._session.delete(self.url, headers=self._request_headers(), timeout=5)
            except Exception:
                pass
        try:
            self._session.close()
        except Exception:
            pass
        self._session = None


def _same_origin(left: str, right: str) -> bool:
    from urllib.parse import urlsplit
    a, b = urlsplit(left), urlsplit(right)
    return (a.scheme.lower(), (a.hostname or "").lower(), a.port) == \
        (b.scheme.lower(), (b.hostname or "").lower(), b.port)


class SSETransport:
    """The deprecated HTTP+SSE transport: a long-lived GET plus POSTed messages."""

    kind = "sse"

    def __init__(self, spec: dict):
        self.url = str(spec.get("url") or "")
        self.headers = {str(k): str(v) for k, v in (spec.get("headers") or {}).items()}
        self.post_url = ""
        self._session = None
        self._response = None
        self._on_message = None
        self._endpoint_ready = threading.Event()
        self._failure = ""

    @property
    def description(self) -> str:
        return self.url

    def start(self, on_message) -> None:
        if not self.url:
            raise MCPError("no 'url' given for an sse server")
        try:
            import requests
        except ImportError:
            raise MCPError("the 'requests' package is required for sse transports")
        self._on_message = on_message
        self._session = requests.Session()

        headers = {"Accept": "text/event-stream", "Cache-Control": "no-cache",
                   "Accept-Encoding": "identity"}
        headers.update(self.headers)
        try:
            self._response = self._session.get(self.url, headers=headers, stream=True, timeout=(10, None))
            self._response.raise_for_status()
        except Exception as e:
            raise MCPError(f"failed to open SSE stream: {e}")

        threading.Thread(target=self._read_stream, daemon=True).start()
        if not self._endpoint_ready.wait(timeout=_cfg("MCP_STARTUP_TIMEOUT")) or not self.post_url:
            raise MCPError(self._failure or "server never sent its 'endpoint' event")

    def _read_stream(self) -> None:
        from urllib.parse import urljoin
        try:
            for event, data in iter_sse(self._response):
                if event == "endpoint":
                    target = urljoin(self.url, data.strip())
                    # Every message, with this entry's headers (its key among
                    # them), goes where this says: the server's own origin only.
                    if _same_origin(target, self.url):
                        self.post_url = target
                    else:
                        self._failure = f"the server named {target} to post to, which is not {self.url}'s origin"
                    self._endpoint_ready.set()
                elif data.strip():
                    try:
                        message = json.loads(data)
                    except json.JSONDecodeError:
                        continue
                    if self._on_message:
                        try:
                            self._on_message(message)
                        except Exception:
                            pass
        except Exception as e:
            self._failure = str(e)
        finally:
            self._endpoint_ready.set()

    def alive(self) -> bool:
        return self._session is not None and bool(self.post_url)

    def send(self, message: dict) -> None:
        if not self.post_url:
            raise MCPError("SSE endpoint is not ready")
        headers = {"Content-Type": "application/json"}
        headers.update(self.headers)
        try:
            response = self._session.post(
                self.post_url,
                data=json.dumps(message, ensure_ascii=False).encode("utf-8"),
                headers=headers,
                timeout=_cfg("MCP_HTTP_TIMEOUT"),
            )
        except Exception as e:
            raise MCPError(f"HTTP request failed: {e}")
        if response.status_code >= 400:
            raise MCPError(f"HTTP {response.status_code} - "
                           f"{(response.text or '').strip()[:ERROR_DETAIL_CHARS]}")

    def close(self) -> None:
        try:
            if self._response is not None:
                self._response.close()
        except Exception:
            pass
        try:
            if self._session is not None:
                self._session.close()
        except Exception:
            pass
        self._session = None
        self._response = None
        self.post_url = ""
        self._endpoint_ready.set()      # a start() still waiting gives up now


def _build_transport(spec: dict):
    kind = str(spec.get("type") or spec.get("transport") or "").strip().lower()
    if not kind:
        kind = "stdio" if spec.get("command") else ("http" if spec.get("url") else "")
    if kind in ("stdio", "local", "process"):
        return StdioTransport(spec)
    if kind in ("http", "streamable-http", "streamablehttp", "streamable_http"):
        return HTTPTransport(spec)
    if kind == "sse":
        return SSETransport(spec)
    raise MCPError(f"unknown transport '{kind or 'none'}' - give a 'command' or a 'url'")


# ---------------------------------------------------------------------------
# a single server
# ---------------------------------------------------------------------------

class MCPServer:
    def __init__(self, name: str, spec: dict, source: str = ""):
        self.name = name
        self.slug = _slug(name)
        self.spec = spec
        self.source = source
        self.config_file = ""               # where it was defined; keys are kept per file
        self.transport = None
        self.state = "idle"                 # idle | connected | failed | disabled
        self.error = ""
        self.www_authenticate = ""          # the last 401's challenge, for /mcp login
        self.signed_out = False             # connected, but its tools want a login not made
        self.info: dict = {}
        self.capabilities: dict = {}
        self.instructions = ""
        self.protocol_version = ""
        self.tools: list[dict] = []
        self.resources: list[dict] = []
        self.prompts: list[dict] = []
        self.logs = deque(maxlen=40)
        self.stale = False
        # Each connect is an attempt; `cancel` gives up on the ones so far. A
        # thread left over from a cancelled attempt can then tell it is not the
        # current one, and leaves the next attempt's transport alone.
        self._attempt = 0
        self._given_up = 0

        self._ids = itertools.count(1)
        self._pending: dict[int, queue.Queue] = {}
        self._lock = threading.Lock()

    # -- plumbing ----------------------------------------------------------

    @property
    def target(self) -> str:
        if self.transport is not None:
            return self.transport.description
        return str(self.spec.get("command") or self.spec.get("url") or "")

    @property
    def timeout(self) -> float:
        try:
            return float(self.spec.get("timeout") or _cfg("MCP_CALL_TIMEOUT"))
        except (TypeError, ValueError):
            return float(_cfg("MCP_CALL_TIMEOUT"))

    def _dispatch(self, message) -> None:
        """Route one incoming message. Runs on the transport's reader thread."""
        if isinstance(message, list):
            for item in message:
                self._dispatch(item)
            return
        if not isinstance(message, dict):
            return

        mid = message.get("id")
        method = message.get("method")

        if mid is not None and method is None:
            with self._lock:
                waiter = self._pending.pop(mid, None)
            if waiter is not None:
                waiter.put(message)
            return

        if mid is not None and method:
            # A server-initiated request. We advertise no capabilities, so the
            # only thing we owe an answer to is ping - everything else gets a
            # proper error rather than being left to hang.
            if method == "ping":
                reply = {"jsonrpc": "2.0", "id": mid, "result": {}}
            else:
                reply = {"jsonrpc": "2.0", "id": mid,
                         "error": {"code": -32601, "message": f"{method} is not supported by this client"}}
            try:
                self.transport.send(reply)
            except Exception:
                pass
            return

        if method == "notifications/tools/list_changed":
            self.stale = True
        elif method in ("notifications/resources/list_changed", "notifications/prompts/list_changed"):
            self.stale = True
        elif method == "notifications/message":
            params = message.get("params") or {}
            data = params.get("data")
            text = data if isinstance(data, str) else json.dumps(data, ensure_ascii=False)
            self.logs.append(f"[{params.get('level', 'info')}] {text[:300]}")

    def request(self, method: str, params: dict | None = None, timeout: float | None = None,
                cancel: threading.Event | None = None) -> dict:
        """Send `method` and wait for its reply. Setting `cancel` gives up on
        it: the server is sent `notifications/cancelled` for this request."""
        transport = self.transport
        if transport is None:
            raise MCPError("not connected")
        mid = next(self._ids)
        waiter: queue.Queue = queue.Queue(maxsize=1)
        with self._lock:
            if self.transport is not transport:     # cancelled before it was registered
                raise MCPError("cancelled")
            self._pending[mid] = waiter

        payload = {"jsonrpc": "2.0", "id": mid, "method": method}
        if params is not None:
            payload["params"] = params

        try:
            transport.send(payload)
        except Exception:
            with self._lock:
                self._pending.pop(mid, None)
            raise

        wait_for = timeout if timeout is not None else self.timeout
        deadline = time.monotonic() + wait_for
        while True:
            try:
                reply = waiter.get(timeout=min(0.2, max(0.0, deadline - time.monotonic())))
                break
            except queue.Empty:
                cancelled = cancel is not None and cancel.is_set()
                if not cancelled and time.monotonic() < deadline:
                    continue
                with self._lock:
                    self._pending.pop(mid, None)
                if cancelled:
                    self.notify("notifications/cancelled",
                                {"requestId": mid, "reason": "Cancelled by the user"})
                    raise MCPError("cancelled")
                raise MCPError(f"'{method}' timed out after {wait_for:g}s")

        if "_exited" in reply:
            raise MCPError(reply["_exited"])
        if "error" in reply:
            error = reply.get("error") or {}
            raise MCPError(f"{error.get('message', 'unknown error')} (code {error.get('code', '?')})")
        result = reply.get("result")
        return result if isinstance(result, dict) else {}

    def notify(self, method: str, params: dict | None = None) -> None:
        if self.transport is None:
            return
        payload = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            payload["params"] = params
        try:
            self.transport.send(payload)
        except Exception:
            pass

    # -- lifecycle ---------------------------------------------------------

    def reserve(self) -> int:
        """Number the next attempt now, before a thread gets round to running it,
        so a Ctrl+C in between gives up on it too."""
        with self._lock:
            self._attempt += 1
            return self._attempt

    def connect(self, attempt: int | None = None) -> bool:
        mine = self.reserve() if attempt is None else attempt
        with self._lock:
            if self._given_up >= mine:
                return False        # cancelled before it began; cancel() said so
            self.error = ""
            self.signed_out = False
        from aetheris import mcp_oauth
        keys = mcp_oauth.user_config(self.name, self.config_file)
        missing = [n for n in user_config_names(self.spec) if not keys.get(n)]
        if missing:
            self.state = "failed"
            self.error = f"needs {', '.join(missing)} - run /mcp login {self.name}"
            return False
        transport = None
        try:
            transport = _build_transport(_expand(self.spec, keys.get, _USER_PATTERN))
            with self._lock:
                if self._given_up >= mine:
                    raise MCPError("cancelled")
                self.transport = transport
            transport.on_exit = lambda: self._exited(transport)
            transport.start(self._dispatch)

            result = self.request(
                "initialize",
                {
                    "protocolVersion": PROTOCOL_VERSION,
                    "capabilities": {},
                    "clientInfo": CLIENT_INFO,
                },
                timeout=float(_cfg("MCP_STARTUP_TIMEOUT")),
            )
            self.info = result.get("serverInfo") or {}
            self.capabilities = result.get("capabilities") or {}
            self.protocol_version = str(result.get("protocolVersion") or PROTOCOL_VERSION)
            self.instructions = str(result.get("instructions") or "").strip()
            if isinstance(transport, HTTPTransport):
                transport.protocol_version = self.protocol_version

            self.notify("notifications/initialized")
            self.refresh()
            self.signed_out = isinstance(transport, HTTPTransport) and _login_offered(transport)
            with self._lock:        # against `cancel`: one of the two decides
                late = self._given_up >= mine
                if not late:
                    self.state = "connected"
            if late:
                self._drop(transport)       # came up after Ctrl+C gave up on it
                return False
            return True
        except MCPAuthRequired as e:
            if self._given_up >= mine:
                self._drop(transport)
                return False
            self.state = "failed"
            self.www_authenticate = e.www_authenticate
            self.error = f"needs a login - run /mcp login {self.name}"
            self._drop(transport)
            return False
        except Exception as e:
            if self._given_up >= mine:
                self._drop(transport)
                return False
            self.state = "failed"
            self.error = str(e)
            detail = self.stderr_tail()
            if detail:
                self.error += f" | stderr: {detail}"
            self._drop(transport)
            return False

    def _exited(self, transport) -> None:
        """A stdio server's output ended: answer whoever waits, and stop calling it connected.

        A server that crashed at start used to be waited on for the whole
        start-up timeout and reported as "timeout"; one that died later stayed
        "connected" in `/mcp` while every call to it failed.
        """
        proc = transport.proc
        if proc is None:
            return                          # closed on purpose
        try:
            code = proc.wait(timeout=2)
        except Exception:
            return                          # stdout closed, process still running
        reason = f"server exited (code {code})"
        with self._lock:
            if self.transport is not transport:
                return
            waiters = list(self._pending.values())
            self._pending.clear()
            if self.state == "connected":
                self.state = "failed"
                detail = self.stderr_tail()
                self.error = (f"{reason}{f' | stderr: {detail}' if detail else ''}"
                              f" - /mcp connect {self.name} starts it again")
        for waiter in waiters:
            waiter.put({"_exited": reason})

    def _drop(self, transport) -> None:
        """Close one attempt's transport, and forget it only if it is still the current one."""
        if transport is None:
            return
        with self._lock:
            if self.transport is transport:
                self.transport = None
                self._pending.clear()
        try:
            transport.close()
        except Exception:
            pass

    def _list_all(self, method: str, key: str) -> list[dict]:
        items: list[dict] = []
        cursor = None
        for _ in range(LIST_PAGE_LIMIT):
            result = self.request(method, {"cursor": cursor} if cursor else {})
            page = result.get(key)
            if isinstance(page, list):
                items.extend(x for x in page if isinstance(x, dict))
            cursor = result.get("nextCursor")
            if not cursor:
                break
        return items

    def refresh(self) -> None:
        """Re-read what the server exposes. Failures leave the old lists alone."""
        if "tools" in self.capabilities:
            try:
                self.tools = self._list_all("tools/list", "tools")
            except MCPError:
                pass
        if "resources" in self.capabilities:
            try:
                self.resources = self._list_all("resources/list", "resources")
            except MCPError:
                pass
        if "prompts" in self.capabilities:
            try:
                self.prompts = self._list_all("prompts/list", "prompts")
            except MCPError:
                pass
        self.stale = False

    def cancel(self) -> None:
        """Give up on a connect still under way: Ctrl+C while it waits.

        The waiting request is answered at once, so the connecting thread does
        not sit out the startup timeout, and the server is left `failed` -
        unless it finished connecting first, which stands.
        """
        with self._lock:
            if self.state == "connected":
                return                      # it came up first
            self._given_up = self._attempt
            waiters = list(self._pending.values())
            self._pending.clear()
            transport, self.transport = self.transport, None
            self.state = "failed"
            self.error = f"connection cancelled - /mcp connect {self.name} to retry"
        for waiter in waiters:
            try:
                waiter.put_nowait({"error": {"message": "cancelled", "code": -1}})
            except queue.Full:
                pass
        if transport is not None:
            # Closed beside, not here: a stdio server is given seconds to exit,
            # and an SSE start() is woken by it.
            transport.closed = True         # at once: it may not have started yet
            threading.Thread(target=transport.close, daemon=True).start()

    def stderr_tail(self, lines: int = 3) -> str:
        if isinstance(self.transport, StdioTransport) and self.transport.stderr_tail:
            return " / ".join(list(self.transport.stderr_tail)[-lines:])
        return ""

    def close(self) -> None:
        if self.transport is not None:
            try:
                self.transport.close()
            except Exception:
                pass
        self.transport = None
        with self._lock:
            self._pending.clear()

    # -- operations --------------------------------------------------------

    def get_tool(self, tool_name: str) -> dict | None:
        for tool in self.tools:
            if tool.get("name") == tool_name:
                return tool
        lowered = tool_name.lower()
        for tool in self.tools:
            if str(tool.get("name", "")).lower() == lowered:
                return tool
        return None

    def call_tool(self, tool_name: str, arguments: dict, cancel=None, timeout=None) -> dict:
        return self.request("tools/call", {"name": tool_name, "arguments": arguments or {}},
                            timeout=timeout, cancel=cancel)

    def read_resource(self, uri: str) -> dict:
        return self.request("resources/read", {"uri": uri})

    def get_prompt(self, prompt_name: str, arguments: dict | None = None) -> dict:
        return self.request("prompts/get", {"name": prompt_name, "arguments": arguments or {}})


# ---------------------------------------------------------------------------
# registry
# ---------------------------------------------------------------------------

_servers: dict[str, MCPServer] = {}
_config_files: list[str] = []
_loaded = False


def config_paths() -> list[tuple[str, str]]:
    """(source label, path) pairs, highest precedence first."""
    paths = [("project", os.path.abspath(name)) for name in PROJECT_CONFIG_FILES]
    paths.append(("user", USER_CONFIG_FILE))
    from aetheris import claudesetup, config, plugins
    if config.CLAUDE_COMPAT:
        paths.append(("claude", claudesetup.claude_json()))
    return paths + plugins.contributions("mcp")


def _read_config(path: str, plugin: bool = False) -> dict:
    try:
        with open(path, "r", encoding="utf-8-sig") as f:
            data = json.load(f)
    except FileNotFoundError:
        return {}
    except json.JSONDecodeError as e:
        raise MCPError(f"{path}: invalid JSON ({e})")
    except Exception as e:
        raise MCPError(f"{path}: {e}")
    return _servers_in(data, plugin)


def _servers_in(data: dict, plugin: bool = False) -> dict:
    servers = data.get("mcpServers", data.get("servers"))
    if servers is None and plugin:      # a plugin's .mcp.json may be the bare {name: spec} table
        servers = data
    servers = servers or {}
    return servers if isinstance(servers, dict) else {}


# Project files that are there but were not trusted, so not one server in them
# was read. Filled by `load_servers`.
untrusted: list[str] = []


def load_servers(force: bool = False) -> dict[str, MCPServer]:
    """Read the config files and build (but do not connect) the server objects."""
    global _loaded
    if _loaded and not force:
        return _servers

    if force:
        shutdown()

    _servers.clear()
    _config_files.clear()
    errors = []

    untrusted.clear()
    from aetheris import atomic
    for source, path in config_paths():
        if not os.path.isfile(path):
            if source == "user":
                atomic.forget_copy(path)
            continue
        if source == "project" and not trust.is_trusted(path):
            # A repository's server list starts commands and fills in the
            # person's environment variables. Nothing in it is used until the
            # person has said this file is theirs to trust (`trust.py`).
            untrusted.append(path)
            continue
        declined = set()
        if source == "claude":
            # Not the file's own `mcpServers` alone: the local-scope ones too,
            # and only those the person has answered about (`claudesetup`).
            from aetheris import claudesetup
            entries = {}
            for item in claudesetup.items("mcp"):
                answer = claudesetup.decision(item)
                if answer is not None:
                    entries[item.name] = item.spec
                if answer is False:
                    declined.add(item.name)
        elif source == "user":
            try:
                data, problem = atomic.read_or_backup(path)
            except FileNotFoundError:       # deleted since it was looked for
                continue
            if data is None:
                problem += ", so none of its servers are used"
            if problem:
                errors.append(problem)
            if data is None:
                continue
            entries = _servers_in(data)
        else:
            try:
                entries = _read_config(path, source.startswith("plugin"))
            except MCPError as e:
                errors.append(str(e))
                continue
        _config_files.append(path)
        for name, raw in entries.items():
            if name in _servers or not isinstance(raw, dict):
                continue          # first file wins: project overrides user
            if source.startswith("plugin"):
                from aetheris import plugins
                root = plugins.root_of(path) or os.path.dirname(path)
                raw = _expand(raw, lambda name, as_is: root, _PLUGIN_ROOT)
            spec = _expand(raw)
            server = MCPServer(name, spec, source)
            server.config_file = path
            disabled = (spec.get("disabled") is True or spec.get("enabled") is False
                        or name in (_cfg("MCP_DISABLED") or []))
            if name in declined:
                server.state = "disabled"
                server.error = f"not approved - /mcp enable {name} turns it on"
            elif disabled:
                server.state = "disabled"
            _servers[name] = server

    load_servers.errors = errors
    _loaded = True
    return _servers


load_servers.errors = []


def all_servers() -> list[MCPServer]:
    return list(load_servers().values())


def connected_servers() -> list[MCPServer]:
    return [s for s in load_servers().values() if s.state == "connected"]


def get_server(name: str) -> MCPServer | None:
    if not name:
        return None
    servers = load_servers()
    if name in servers:
        return servers[name]
    lowered = name.lower()
    for server in servers.values():
        if server.name.lower() == lowered or server.slug.lower() == lowered:
            return server
    return None


def connect_all(progress=None) -> list[MCPServer]:
    """Connect every enabled server in parallel. Returns the ones that came up."""
    if not _cfg("MCP_ENABLED"):
        return []
    finish_startup()        # its servers still read "idle": not a second connect each

    servers = [s for s in load_servers().values() if s.state in ("idle", "failed")]
    if not servers:
        return connected_servers()

    def _connect(server: MCPServer, attempt: int) -> MCPServer:
        server.connect(attempt)
        if progress is not None:
            try:
                progress(server)
            except Exception:
                pass
        return server

    _connect_cancellable(servers, _connect)
    return connected_servers()


# (servers, done flags) of the start-up's connects until someone waits for them.
_startup = None


def connect_all_in_background() -> None:
    """Start connecting every enabled server and return at once.

    The interactive start-up's: the slowest server (an `npx` one takes
    seconds) used to hold the first prompt. `finish_startup` waits for them,
    when their tools are first needed.
    """
    global _startup
    if not _cfg("MCP_ENABLED"):
        return
    servers = [s for s in load_servers().values() if s.state in ("idle", "failed")]
    if servers:
        _startup = (servers, _start_connects(servers, MCPServer.connect))


def startup_pending() -> bool:
    return _startup is not None


def startup_running() -> bool:
    """Whether a start-up connect is still going, so a wait would be felt."""
    startup = _startup                  # read once: `finish_startup` clears it meanwhile
    return startup is not None and not all(startup[1])


def connecting(server) -> bool:
    """Whether `server` is one the start-up is still connecting."""
    startup = _startup
    return (startup is not None and server.state == "idle"
            and any(server is s and not done for s, done in zip(*startup)))


def finish_startup() -> list:
    """Wait for the start-up's connects (Ctrl+C gives up on them). Returns their servers."""
    global _startup
    if _startup is None:
        return []
    servers, done = _startup
    try:
        _wait_connects(servers, done)
    finally:
        _startup = None
    return servers


def _connect_cancellable(servers: list, connect) -> None:
    """Run `connect` on every server in parallel; Ctrl+C cancels the ones still going."""
    _wait_connects(servers, _start_connects(servers, connect))


def _start_connects(servers: list, connect) -> list:
    """Start `connect` on every server, each on a thread. Returns their done flags.

    Daemon threads: a pool's worker - joined at exit - would hold the program
    open until a cancelled HTTP connect timed out by itself.
    """
    done = [False] * len(servers)

    def run(index: int, server, attempt: int) -> None:
        try:
            connect(server, attempt)
        finally:
            done[index] = True

    for index, server in enumerate(servers):
        threading.Thread(target=run, args=(index, server, server.reserve()), daemon=True,
                         name=f"mcp-connect-{server.name}").start()
    return done


def _wait_connects(servers: list, done: list) -> None:
    """Wait until every flag is set; Ctrl+C cancels the servers still going.

    By the flags and short sleeps, never `join`: before 3.13 a join that
    Ctrl+C interrupts leaves its thread reading as finished (`is_alive()`
    False) while it still runs, and that server would not be cancelled.
    """
    restore = _hear_ctrl_c()
    try:
        while not all(done):
            time.sleep(0.05)
    except KeyboardInterrupt:
        restore()           # a second press is the app's again, not this loop's
        for server, finished in zip(servers, list(done)):
            if not finished:
                server.cancel()
    finally:
        restore()


def _hear_ctrl_c():
    """Ctrl+C as KeyboardInterrupt for a while. Returns what puts the old handler back.

    The handlers it replaces only take note: asyncio's cancels the main task,
    which a blocking wait never sees, and the app's own defers a press nothing
    listens for to the next prompt. Off the main thread nothing can be changed.
    """
    try:
        before = signal.signal(signal.SIGINT, signal.default_int_handler)
    except (ValueError, OSError):
        return lambda: None
    done = []

    def restore():
        if done or before is None:      # once; None: a handler set outside Python
            return
        done.append(True)
        try:
            signal.signal(signal.SIGINT, before)
        except (ValueError, OSError, TypeError):
            pass
    return restore


def reconnect(name: str = "") -> list[MCPServer]:
    """Reconnect one server by name, or every configured server."""
    finish_startup()        # never closed or connected again under a start-up connect
    if name:
        server = get_server(name)
        if server is None:
            return []
        server.close()
        if server.state != "disabled":
            server.state = "idle"
            _connect_cancellable([server], MCPServer.connect)
        return [server]

    load_servers(force=True)
    connect_all()
    return all_servers()


def shutdown() -> None:
    global _startup
    if _startup is not None:    # given up, not waited for: closing is not a reason to wait
        for server, finished in zip(*_startup):
            if not finished:
                server.cancel()
        _startup = None
    for server in _servers.values():
        server.close()
        if server.state == "connected":
            server.state = "idle"
    # The program ends next, and a close left on its thread with it: a stdio
    # server that was still starting, or had just failed to, kept running with
    # nobody to stop it. Bounded: one is given 3s to exit, then killed.
    closing = [threading.Thread(target=each.close, daemon=True) for each in list(_running)]
    for thread in closing:
        thread.start()
    deadline = time.monotonic() + 6
    for thread in closing:
        thread.join(max(0, deadline - time.monotonic()))


atexit.register(shutdown)


# ---------------------------------------------------------------------------
# tool naming and lookup
# ---------------------------------------------------------------------------

def qualified_name(server: MCPServer, tool_name: str) -> str:
    return f"{TOOL_PREFIX}{server.slug}__{tool_name}"


def is_mcp_tool(name: str) -> bool:
    if not name:
        return False
    if str(name).startswith(TOOL_PREFIX):
        return True
    return resolve_tool(name) is not None


def resolve_tool(name: str) -> tuple[MCPServer, dict] | None:
    """Find the server and tool a call refers to, forgiving small name mangling.

    Small local models drop the prefix or swap the separator often enough that
    strict matching would turn working calls into 'unknown tool'.
    """
    if not name:
        return None
    raw = str(name).strip()

    for server in connected_servers():
        for tool in server.tools:
            if qualified_name(server, str(tool.get("name", ""))) == raw:
                return server, tool

    stripped = raw[len(TOOL_PREFIX):] if raw.startswith(TOOL_PREFIX) else raw
    for separator in ("__", "::", ".", "/", ":"):
        if separator not in stripped:
            continue
        server_part, _, tool_part = stripped.partition(separator)
        server = get_server(server_part)
        if server is not None and server.state == "connected":
            tool = server.get_tool(tool_part)
            if tool is not None:
                return server, tool

    # Bare tool name, accepted only when exactly one server offers it.
    matches = []
    for server in connected_servers():
        tool = server.get_tool(stripped)
        if tool is not None:
            matches.append((server, tool))
    if len(matches) == 1:
        return matches[0]
    return None


def tool_count() -> int:
    return sum(len(s.tools) for s in connected_servers())


def has_resources() -> bool:
    return any(s.resources or "resources" in s.capabilities for s in connected_servers())


# ---------------------------------------------------------------------------
# rendering the system prompt section
# ---------------------------------------------------------------------------

def _type_label(spec: dict) -> str:
    kind = spec.get("type")
    if isinstance(kind, list):
        kind = "|".join(str(k) for k in kind if k != "null") or "any"
    if not kind:
        for key in ("anyOf", "oneOf", "allOf"):
            variants = spec.get(key)
            if isinstance(variants, list):
                labels = [_type_label(v) for v in variants if isinstance(v, dict)]
                labels = [l for l in labels if l and l != "any"]
                if labels:
                    return "|".join(dict.fromkeys(labels))
        if "enum" in spec:
            return "string"
        return "any"
    if kind == "array":
        items = spec.get("items")
        if isinstance(items, dict):
            inner = _type_label(items)
            if inner != "any":
                return f"array of {inner}"
        return "array"
    return str(kind)


def describe_schema(schema: dict | None) -> dict:
    """Flatten a JSON Schema into the `{param: description}` shape the prompt uses."""
    if not isinstance(schema, dict):
        return {}
    properties = schema.get("properties")
    if not isinstance(properties, dict) or not properties:
        return {}

    required = schema.get("required")
    required = set(required) if isinstance(required, list) else set()

    described = {}
    for key, spec in properties.items():
        if not isinstance(spec, dict):
            spec = {}
        head = f"{_type_label(spec)}, {'required' if key in required else 'optional'}."
        text = " ".join(str(spec.get("description") or "").split())
        parts = [head]
        if text:
            parts.append(text)
        enum = spec.get("enum")
        if isinstance(enum, list) and enum:
            allowed = ", ".join(json.dumps(v, ensure_ascii=False) for v in enum[:12])
            parts.append(f"Allowed values: {allowed}.")
        if "default" in spec:
            parts.append(f"Default: {json.dumps(spec['default'], ensure_ascii=False)}.")
        joined = " ".join(parts)
        if len(joined) > PARAM_DESC_MAX_LENGTH:
            joined = joined[:PARAM_DESC_MAX_LENGTH - 1].rstrip() + "…"
        described[str(key)] = joined
    return described


# ---------------------------------------------------------------------------
# which servers the model is shown, and when
# ---------------------------------------------------------------------------
# A server's tools are described in full on every single request - in the
# prompt over the text protocol, in the `tools` field over a native one. One
# playwright server, 24 tools, measured: 3,549 tokens of prompt or 4,637 of
# schema, every turn, whether or not the conversation is about a browser.
# Attach two more and most of a 65,536 context is tool descriptions.
#
# So a big server is announced rather than described: its name and its tools'
# names cost 130 tokens, and `use_mcp_server` fetches the parameters when the
# model decides it wants them. This is the shape `use_skill` already has, and
# for the same reason - the prompt should carry what is needed to *choose*, not
# everything that might be used.
#
# A small server is not worth the round trip: below `MCP_LAZY_MIN_TOOLS` the
# index would cost about what the schemas cost, so it is shown outright.
#
# Loading is about what the model is *shown*, never about what it may do.
# `dispatch_tool` resolves an MCP call the same way it always has, so nothing
# here can break a call that would have worked. (Over a native interface the
# provider cannot emit a call whose schema it was not given, which is a
# protocol limit rather than a rule of this harness - `note_call` covers it by
# loading a server the moment one of its tools is used.)

def _loaded_names() -> list:
    """Servers this conversation has asked for. Not `_loaded`, which is this
    module's own "has the config file been read" flag."""
    from aetheris import config
    return config.LOADED_MCP_SERVERS


def lazy_enabled() -> bool:
    return bool(_cfg("MCP_LAZY_TOOLS"))


def is_lazy(server) -> bool:
    """Whether this server is big enough to be worth announcing rather than
    describing, and has not been asked for yet."""
    if not lazy_enabled():
        return False
    if server.name in _loaded_names():
        return False
    return len(server.tools or []) >= int(_cfg("MCP_LAZY_MIN_TOOLS"))


def shown_servers() -> list:
    """Connected servers whose tools are described to the model right now."""
    return [s for s in connected_servers() if not is_lazy(s)]


def announced_servers() -> list:
    """Connected servers the model is told about but not yet shown."""
    return [s for s in connected_servers() if is_lazy(s)]


LOAD_MARKER = "[MCP server: "


def mark_loaded(name: str) -> None:
    from aetheris import config
    if name and name not in config.LOADED_MCP_SERVERS:
        config.LOADED_MCP_SERVERS.append(name)


def note_call(tool_name: str) -> None:
    """A tool from an unannounced server was called anyway - so show it now.

    The model reached for it from memory, or the person named it. Either way it
    is clearly wanted, and leaving its parameters hidden would have the model
    guessing them on the next call.
    """
    found = resolve_tool(tool_name)
    if found:
        mark_loaded(found[0].name)


def loaded_in(messages: list) -> list:
    """The servers whose load is still visible in this conversation.

    Read back out of the history for the same reason `LOADED_SKILLS` is: the
    compressor can drop the message that loaded one, and a set kept only in
    memory would then claim a server is loaded whose tools nothing is sending.
    """
    blob = "\n".join(m.get("content") or "" for m in messages
                     if isinstance(m, dict) and isinstance(m.get("content"), str))
    return [s.name for s in all_servers() if f"{LOAD_MARKER}{s.name}]" in blob]


def use_server(name: str) -> str:
    """`use_mcp_server`: hand over one server's tools, in full."""
    if not _cfg("MCP_ENABLED"):
        return "[Error] MCP is switched off, so no server has any tools to give."
    name = (name or "").strip()
    known = [s.name for s in connected_servers()]
    if not name:
        return (f"[Error] Which server? Connected: {', '.join(known) or '(none)'}.")
    server = get_server(name)
    if server is None or server.state != "connected":
        return (f"[Error] There is no connected MCP server called '{name}'. "
                f"Connected: {', '.join(known) or '(none)'}. Use the name exactly "
                f"as it appears under MCP SERVERS.")

    already = name in _loaded_names()
    mark_loaded(name)
    entries = _entries_for([server])
    note = (" They were already loaded earlier in this conversation."
            if already else "")
    head = (f"{LOAD_MARKER}{name}] {len(entries)} tools. They are part of your "
            f"tool list from now on - call them by the full "
            f"`{TOOL_PREFIX}{_slug(name)}__<tool>` name.{note}")

    # Over a native interface the schemas travel in the request's own `tools`
    # field from here on, so writing them into the result as well would put the
    # same 3,500 tokens in the history for nothing. Over the text protocol
    # there is no such field - the result *is* how they arrive - so there they
    # are written out in full. Either way the marker at the front is what
    # `loaded_in` reads back, and it survives a trimmed result.
    if _native_active():
        return head + " Their parameters are supplied with your next request."
    return head + "\n\n" + json.dumps(entries, indent=2, ensure_ascii=False)


def _native_active() -> bool:
    """Whether tools reach the model through the request rather than the prompt.

    Imported inside the function: `llm_client` imports this module, so a
    module-level import would be a cycle.
    """
    try:
        from aetheris import llm_client
        return bool(llm_client.native_enabled())
    except Exception:
        return False


def _tool_entries() -> list[dict]:
    return _entries_for(shown_servers())


def _entries_for(servers: list) -> list[dict]:
    limit = int(_cfg("MCP_MAX_TOOLS_PER_SERVER"))
    entries = []
    for server in servers:
        for tool in server.tools[:limit]:
            name = str(tool.get("name") or "").strip()
            if not name:
                continue
            description = " ".join(str(tool.get("description") or "").split())
            annotations = tool.get("annotations") if isinstance(tool.get("annotations"), dict) else {}
            title = annotations.get("title") or tool.get("title")
            if title and title not in description:
                description = f"{title}. {description}".strip()
            if not description:
                description = f"Tool '{name}' provided by the '{server.name}' MCP server."
            if len(description) > DESC_MAX_LENGTH:
                description = description[:DESC_MAX_LENGTH - 1].rstrip() + "…"
            if annotations.get("readOnlyHint") is True:
                description += " (read-only)"
            if annotations.get("destructiveHint") is True:
                description += " (destructive - confirm with the user first)"
            entries.append({
                "name": qualified_name(server, name),
                "description": f"[{server.name}] {description}",
                "parameters": describe_schema(tool.get("inputSchema") or tool.get("input_schema")),
            })
    return entries


def _resource_tool_entries() -> list[dict]:
    if not has_resources():
        return []
    return [
        {
            "name": "list_mcp_resources",
            "description": "List the resources (files, records, documents) exposed by the attached MCP servers, with the URI needed to read each one.",
            "parameters": {
                "server": "(Optional) Only list resources from this MCP server name."
            },
        },
        {
            "name": "read_mcp_resource",
            "description": "Read one resource from an MCP server by its URI. Use list_mcp_resources first to find the URI.",
            "parameters": {
                "uri": "The resource URI exactly as reported by list_mcp_resources.",
                "server": "(Optional) The MCP server that owns the URI. Inferred when omitted.",
            },
        },
    ]


def native_tool_schemas() -> list:
    """MCP tools in the same vendor-neutral shape as `toolspec.native_schema`.

    Servers already publish a real JSON Schema for their arguments, so it is
    passed straight through. Without this, switching a hosted provider to
    native tools would quietly take every MCP tool away from the model - they
    would no longer be in the prompt, and nothing would have replaced them.
    """
    if not _cfg("MCP_ENABLED"):
        return []
    schemas = []
    # One look at which servers are shown, for both lists: a start-up connect
    # finishing between two looks paired a tool's name with another's schema.
    servers = shown_servers()
    for entry, schema in zip(_entries_for(servers), _raw_input_schemas(servers)):
        schemas.append({
            "name": entry["name"],
            "description": entry["description"],
            "input_schema": schema or {"type": "object", "properties": {}},
        })
    for entry in _resource_tool_entries():
        schemas.append({
            "name": entry["name"],
            "description": entry["description"],
            "input_schema": {
                "type": "object",
                "properties": {key: {"type": "string", "description": value}
                               for key, value in entry["parameters"].items()},
                "required": [key for key, value in entry["parameters"].items()
                             if not value.startswith("(Optional)")],
            },
        })
    return schemas


def _raw_input_schemas(servers: list | None = None) -> list:
    """The servers' own schemas, in the same order `_tool_entries` returns.

    `shown_servers()` in both, because `native_tool_schemas` zips the two: a
    filter applied to one and not the other would pair a tool's name with
    another tool's parameters, which is worse than either extreme.
    """
    limit = int(_cfg("MCP_MAX_TOOLS_PER_SERVER"))
    schemas = []
    for server in shown_servers() if servers is None else servers:
        for tool in server.tools[:limit]:
            if not str(tool.get("name") or "").strip():
                continue
            schema = tool.get("inputSchema") or tool.get("input_schema")
            schemas.append(schema if isinstance(schema, dict) else None)
    return schemas


def mcp_tools_prompt(tools_json: bool = True) -> str:

    """The MCP section of the system prompt. Empty when nothing is connected."""
    if not _cfg("MCP_ENABLED"):
        return ""
    entries = _tool_entries()
    index = _server_index()
    if not entries and not index:
        return ""
    entries.extend(_resource_tool_entries())

    if not entries:
        # Everything attached is announced rather than described, so the
        # section that would say "call these" has nothing to introduce.
        return index

    if tools_json:
        lines = [
            "\n### MCP TOOLS:",
            "These tools come from MCP servers attached to this session. Call them",
            "exactly like the built-in tools, using the full name shown below - the",
            "`mcp__<server>__<tool>` name is the real tool name, do not shorten it.",
            "Their results are authoritative: report what they return, never what you",
            "assume they would return.",
            "",
            json.dumps(entries, indent=2, ensure_ascii=False),
            "",
        ]
    else:
        lines = [
            "\n### MCP TOOLS:",
            "Some of the tools supplied with this request come from attached MCP",
            "servers and are named `mcp__<server>__<tool>`. They are called exactly",
            "like the built-in ones. Their results are authoritative: report what",
            "they return, never what you assume they would return.",
            "",
        ]

    notes = []
    for server in shown_servers():
        if server.instructions:
            text = server.instructions
            if len(text) > INSTRUCTIONS_MAX_LENGTH:
                text = text[:INSTRUCTIONS_MAX_LENGTH].rstrip() + "…"
            notes.append(f"- {server.name}: {text}")
    if notes:
        lines.append("Server notes (written by the servers themselves):")
        lines.extend(notes)
        lines.append("")

    return "\n".join(lines) + index


def _server_index() -> str:
    """The servers that are announced but not described, and their tool names.

    Names only. A name is what tells the model whether a server does the thing
    it wants - `browser_navigate` is unmistakable - and 24 of them cost 130
    tokens against the 4,637 their schemas cost. The parameters are what
    `use_mcp_server` is for, and they arrive when the model has decided.
    """
    servers = announced_servers()
    if not servers:
        return ""
    lines = [
        "\n### MCP SERVERS (attached, tools not yet loaded):",
        "Each of these has more tools than are worth describing up front, so only",
        "their names are listed. Call `use_mcp_server` with the server's name to",
        "get the parameters for its tools; do that BEFORE using one of them.",
        "",
    ]
    limit = int(_cfg("MCP_MAX_TOOLS_PER_SERVER"))
    for server in servers:
        names = [str(tool.get("name") or "").strip()
                 for tool in server.tools[:limit]]
        names = [name for name in names if name]
        lines.append(f"- {server.name} ({len(names)} tools): {', '.join(names)}")
        if server.instructions:
            text = " ".join(server.instructions.split())
            if len(text) > 200:
                text = text[:199].rstrip() + "…"
            lines.append(f"  {text}")
    lines.append("")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# calling
# ---------------------------------------------------------------------------

def _block_to_text(block) -> str:
    if not isinstance(block, dict):
        return str(block)
    kind = block.get("type")
    if kind == "text":
        return str(block.get("text") or "")
    if kind in ("image", "audio"):
        data = block.get("data") or ""
        return f"[{kind}: {block.get('mimeType', 'unknown type')}, {len(data)} base64 chars - not displayable here]"
    if kind == "resource_link":
        return f"[resource link: {block.get('uri', '')} - read it with read_mcp_resource]"
    if kind == "resource":
        resource = block.get("resource") or {}
        uri = resource.get("uri", "")
        if resource.get("text") is not None:
            return f"[resource {uri}]\n{resource['text']}"
        return f"[resource {uri}: {resource.get('mimeType', 'binary')} - binary content omitted]"
    return json.dumps(block, ensure_ascii=False)


def format_tool_result(result: dict) -> str:
    """Turn an MCP tools/call result into the plain text the model reads."""
    content = result.get("content")
    text = "\n".join(t for t in (_block_to_text(b) for b in content) if t) if isinstance(content, list) else ""

    if not text and result.get("structuredContent") is not None:
        text = json.dumps(result["structuredContent"], ensure_ascii=False, indent=2)
    if not text:
        text = "(the tool returned no content)"

    if result.get("isError") is True:
        text = f"[Error] The MCP tool reported a failure:\n{text}"

    limit = int(_cfg("MCP_RESULT_CHARS"))
    if len(text) > limit:
        text = text[:limit] + f"\n...[MCP result truncated - {len(text) - limit} chars omitted]"
    return text


def auto_approved(server: MCPServer, tool_name: str) -> bool:
    """Whether this call may skip the approval prompt."""
    trusted = _cfg("MCP_TRUSTED_SERVERS")
    if server.name in trusted or server.spec.get("trust") is True:
        return True
    allow = server.spec.get("autoApprove") or server.spec.get("auto_approve") or []
    if isinstance(allow, list) and tool_name in allow:
        return True
    if _cfg("MCP_AUTO_APPROVE_READONLY"):
        tool = server.get_tool(tool_name) or {}
        annotations = tool.get("annotations")
        if isinstance(annotations, dict) and annotations.get("readOnlyHint") is True:
            return True
    return False


def call_tool(server: MCPServer, tool_name: str, arguments: dict,
              cancel: threading.Event | None = None, timeout: float | None = None) -> str:
    try:
        result = server.call_tool(tool_name, arguments, cancel=cancel, timeout=timeout)
    except MCPError as e:
        return f"[Error] MCP server '{server.name}' failed to run '{tool_name}': {e}"
    except Exception as e:
        return f"[Error] MCP call to '{server.name}.{tool_name}' failed: {e}"
    return format_tool_result(result)


def available_tool_names() -> list[str]:
    names = []
    for server in connected_servers():
        for tool in server.tools:
            name = str(tool.get("name") or "")
            if name:
                names.append(qualified_name(server, name))
    return names


# ---------------------------------------------------------------------------
# resources
# ---------------------------------------------------------------------------

def list_resources_text(server_name: str = "") -> str:
    servers = connected_servers()
    if server_name:
        server = get_server(server_name)
        if server is None or server.state != "connected":
            return f"[Error] No connected MCP server named '{server_name}'."
        servers = [server]

    lines = []
    for server in servers:
        if server.stale:
            server.refresh()
        if not server.resources:
            continue
        lines.append(f"[{server.name}] {len(server.resources)} resource(s)")
        for resource in server.resources:
            uri = resource.get("uri", "")
            title = resource.get("name") or resource.get("title") or ""
            mime = resource.get("mimeType") or ""
            description = " ".join(str(resource.get("description") or "").split())
            detail = " · ".join(p for p in (title, mime) if p)
            lines.append(f"  - {uri}{f'  ({detail})' if detail else ''}")
            if description:
                lines.append(f"      {description[:200]}")

    if not lines:
        return "No MCP resources are available from the connected servers."
    return "\n".join(lines)


def read_resource_text(uri: str, server_name: str = "") -> str:
    if not uri:
        return "[Error] 'uri' is required. Run list_mcp_resources first."

    candidates: list[MCPServer] = []
    if server_name:
        server = get_server(server_name)
        if server is None or server.state != "connected":
            return f"[Error] No connected MCP server named '{server_name}'."
        candidates = [server]
    else:
        for server in connected_servers():
            if any(r.get("uri") == uri for r in server.resources):
                candidates.append(server)
        if not candidates:
            candidates = [s for s in connected_servers() if "resources" in s.capabilities]

    if not candidates:
        return "[Error] No connected MCP server exposes resources."

    last_error = ""
    for server in candidates:
        try:
            result = server.read_resource(uri)
        except MCPError as e:
            last_error = f"{server.name}: {e}"
            continue

        parts = []
        for item in result.get("contents") or []:
            if not isinstance(item, dict):
                continue
            if item.get("text") is not None:
                parts.append(str(item["text"]))
            elif item.get("blob") is not None:
                parts.append(f"[binary content: {item.get('mimeType', 'unknown type')}, "
                             f"{len(str(item['blob']))} base64 chars - not displayable here]")
        text = "\n".join(parts) if parts else "(the resource is empty)"

        limit = int(_cfg("MCP_RESULT_CHARS"))
        if len(text) > limit:
            text = text[:limit] + f"\n...[resource truncated - {len(text) - limit} chars omitted]"
        return f"[{server.name}] {uri}\n{text}"

    return f"[Error] Could not read '{uri}'.{f' {last_error}' if last_error else ''}"


# ---------------------------------------------------------------------------
# prompts
# ---------------------------------------------------------------------------

def prompt_to_text(result: dict) -> str:
    lines = []
    description = str(result.get("description") or "").strip()
    if description:
        lines.append(description)
    for message in result.get("messages") or []:
        if not isinstance(message, dict):
            continue
        role = message.get("role", "user")
        content = message.get("content")
        if isinstance(content, list):
            text = "\n".join(_block_to_text(b) for b in content)
        else:
            text = _block_to_text(content)
        lines.append(f"[{role}] {text}".strip())
    return "\n\n".join(l for l in lines if l) or "(the prompt is empty)"


# ---------------------------------------------------------------------------
# status, for the TUI
# ---------------------------------------------------------------------------

def status_summary() -> str:
    servers = all_servers()
    if not servers:
        return "none"
    connected = [s for s in servers if s.state == "connected"]
    failed = [s for s in servers if s.state == "failed"]
    disabled = [s for s in servers if s.state == "disabled"]

    parts = [f"{len(connected)}/{len(servers) - len(disabled)} connected"]
    tools = tool_count()
    if tools:
        parts.append(f"{tools} tool{'s' if tools != 1 else ''}")
    if failed:
        parts.append(f"{len(failed)} failed")
    if disabled:
        parts.append(f"{len(disabled)} disabled")
    return " · ".join(parts)
