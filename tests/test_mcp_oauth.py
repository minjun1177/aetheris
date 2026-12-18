"""MCP OAuth, end to end, against an authorization server and an MCP server
run in this process.

The "browser" is a thread that follows the authorization URL, so the whole
flow runs for real: 401, metadata discovery, dynamic registration, PKCE,
the loopback callback, the token exchange, the authorised connection - and a
refresh when the access token is refused.
"""
import atexit
import base64
import hashlib
import json
import os
import shutil
import sys
import tempfile
import threading
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
tempfile.tempdir = tempfile.mkdtemp(prefix="mcp_oauth-run-")  # every temp path below lands here
atexit.register(shutil.rmtree, tempfile.tempdir, ignore_errors=True)

os.environ["AETHERIS_HOME"] = tempfile.mkdtemp(prefix="oauth-home-")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from aetheris import config
config.MCP_ENABLED = False
config.SAVE_CHAT_HISTORY = False

import requests  # noqa: E402

from aetheris import mcp_client, mcp_oauth, tools, vault  # noqa: E402

failures = []


def check(label, ok, extra=""):
    if not ok:
        failures.append(label)
    print(f"  [{'ok  ' if ok else 'FAIL'}] {label}{f'  {extra}' if extra else ''}")


state = {"codes": {}, "valid": set(), "seen": []}


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _json(self, status, body, headers=()):
        data = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        for k, v in headers:
            self.send_header(k, v)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        path = urllib.parse.urlsplit(self.path)
        if path.path in ("/.well-known/oauth-protected-resource/mcp",
                         "/.well-known/oauth-protected-resource/open"):
            return self._json(200, {"resource": f"{BASE}/{path.path.rsplit('/', 1)[1]}",
                                    "authorization_servers": [BASE]})
        if path.path == "/.well-known/oauth-authorization-server":
            return self._json(200, {"issuer": BASE, "authorization_endpoint": f"{BASE}/authorize",
                                    "token_endpoint": f"{BASE}/token",
                                    "registration_endpoint": f"{BASE}/register",
                                    "code_challenge_methods_supported": ["S256"]})
        if path.path == "/authorize":
            q = dict(urllib.parse.parse_qsl(path.query))
            state["seen"].append(("authorize", q))
            code = "code-1"
            state["codes"][code] = q
            self.send_response(302)
            self.send_header("Location", f"{q['redirect_uri']}?code={code}&state={q['state']}")
            self.end_headers()
            return
        self.send_response(404)
        self.end_headers()

    def do_POST(self):
        body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        path = urllib.parse.urlsplit(self.path).path
        if path == "/register":
            state["seen"].append(("register", json.loads(body)))
            return self._json(201, {"client_id": "client-xyz"})
        if path == "/token":
            form = dict(urllib.parse.parse_qsl(body.decode()))
            state["seen"].append(("token", form))
            if form["grant_type"] == "authorization_code":
                asked = state["codes"].pop(form["code"], None)
                digest = base64.urlsafe_b64encode(
                    hashlib.sha256(form["code_verifier"].encode()).digest()).decode().rstrip("=")
                if not asked or digest != asked["code_challenge"]:
                    return self._json(400, {"error": "invalid_grant"})
                state["valid"].add("access-1")
                return self._json(200, {"access_token": "access-1", "refresh_token": "refresh-1",
                                        "expires_in": 3600})
            if form["grant_type"] == "refresh_token" and form["refresh_token"] == "refresh-1":
                state["valid"].add("access-2")
                return self._json(200, {"access_token": "access-2", "expires_in": 3600})
            return self._json(400, {"error": "invalid_grant"})
        if path in ("/mcp", "/open", "/public"):
            token = (self.headers.get("Authorization") or "").removeprefix("Bearer ")
            # /open lets anyone list its tools, as Google's servers do; /public has no login at all.
            if path == "/mcp" and token not in state["valid"]:
                return self._json(401, {"error": "unauthorized"}, headers=[(
                    "WWW-Authenticate",
                    f'Bearer resource_metadata="{BASE}/.well-known/oauth-protected-resource/mcp"')])
            message = json.loads(body)
            if "id" not in message:
                self.send_response(202)
                self.end_headers()
                return
            result = ({"protocolVersion": "2025-06-18", "capabilities": {"tools": {}},
                       "serverInfo": {"name": "fake"}}
                      if message["method"] == "initialize" else {"tools": []})
            return self._json(200, {"jsonrpc": "2.0", "id": message["id"], "result": result})
        self.send_response(404)
        self.end_headers()


httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
BASE = f"http://127.0.0.1:{httpd.server_address[1]}"
threading.Thread(target=httpd.serve_forever, daemon=True).start()


def browser(url):
    threading.Thread(target=lambda: requests.get(url, timeout=10), daemon=True).start()


print("--- a server that needs a login says so ---")
server = mcp_client.MCPServer("secured", {"url": f"{BASE}/mcp"})
check("connecting without a token fails", not server.connect())
check("and the error names the command", "/mcp login secured" in server.error, server.error)
check("keeping the challenge for the login", "resource_metadata" in server.www_authenticate)

print("\n--- one that lists its tools to anyone, but has a login ---")
listed = mcp_client.MCPServer("listed", {"url": f"{BASE}/open"})
check("connects", listed.connect(), listed.error)
check("but is not taken for signed in: it publishes where to log in", listed.signed_out)
listed.close()
public = mcp_client.MCPServer("public", {"url": f"{BASE}/public"})
check("one with no login to make is just connected", public.connect() and not public.signed_out)
public.close()
keyed_header = mcp_client.MCPServer("headed", {"url": f"{BASE}/open",
                                               "headers": {"Authorization": "Bearer mine"}})
check("and one given its own Authorization is taken at its word",
      keyed_header.connect() and not keyed_header.signed_out)
keyed_header.close()
api_key = mcp_client.MCPServer("api-key", {"url": f"{BASE}/open", "headers": {"X-API-Key": "k"}})
check("so is one with a key header of another name", api_key.connect() and not api_key.signed_out)
api_key.close()
real_has_login = mcp_oauth.has_login
mcp_oauth.has_login = lambda url: (_ for _ in ()).throw(OSError("store unreadable"))
try:
    troubled = mcp_client.MCPServer("troubled", {"url": f"{BASE}/open"})
    check("a login store that cannot be read does not fail the connect",
          troubled.connect() and not troubled.signed_out, troubled.error)
    troubled.close()
finally:
    mcp_oauth.has_login = real_has_login
listed.signed_out = True
listed.spec = {"url": f"{BASE}/public"}
check("a reconnect asks again, not keeping the last answer",
      listed.connect() and not listed.signed_out, listed.error)
listed.close()

print("\n--- the login ---")
mcp_oauth.login(f"{BASE}/mcp", {}, server.www_authenticate, open_browser=browser, say=lambda t: None)
kinds = [k for k, _ in state["seen"]]
check("it registered, authorised and exchanged a code", kinds == ["register", "authorize", "token"], kinds)
authorize = dict(state["seen"])["authorize"]
check("with PKCE S256", authorize.get("code_challenge_method") == "S256")
check("and the resource on both requests",
      authorize.get("resource") == f"{BASE}/mcp" and dict(state["seen"])["token"].get("resource") == f"{BASE}/mcp")
check("the token is stored", mcp_oauth.access_token(f"{BASE}/mcp") == "access-1")
check("owner-only", os.stat(mcp_oauth.TOKEN_PATH).st_mode & 0o077 == 0 or os.name == "nt")

check("now the server connects", server.connect(), server.error)
check("signed in", not server.signed_out)

print("\n--- a refused token is refreshed once ---")
state["valid"].discard("access-1")
server.close()
check("it reconnects on a refreshed token", server.connect(), server.error)
check("which is stored", mcp_oauth.access_token(f"{BASE}/mcp") == "access-2")
server.close()

print("\n--- the tokens are the harness's own secrets ---")
check("hidden from tool output", "access-2" not in vault.redact("token is access-2 here"))
config.AUTO_ALLOW = True
refused = tools.dispatch_tool("read_file", {"filepath": mcp_oauth.TOKEN_PATH})
check("and no tool may read the file", "refused" in refused, refused[:120])

print("\n--- discovery order and refusals ---")
check("path-inserted well-known first",
      mcp_oauth.resource_metadata_urls("https://x.io/a/mcp", {})[0]
      == "https://x.io/.well-known/oauth-protected-resource/a/mcp")
check("issuer with a path, in the spec's order",
      mcp_oauth.server_metadata_urls("https://a.io/t1") == [
          "https://a.io/.well-known/oauth-authorization-server/t1",
          "https://a.io/.well-known/openid-configuration/t1",
          "https://a.io/t1/.well-known/openid-configuration"])
check("plain http to another host is not a login endpoint", not mcp_oauth._secure("http://evil.io/authorize"))
check("logout forgets it", mcp_oauth.forget(f"{BASE}/mcp") and not mcp_oauth.has_login(f"{BASE}/mcp"))
check("a resource_metadata on another origin is not fetched",
      mcp_oauth.resource_metadata_urls("https://x.io/mcp", {"resource_metadata": "http://169.254.169.254/x"})
      == ["https://x.io/.well-known/oauth-protected-resource/mcp",
          "https://x.io/.well-known/oauth-protected-resource"])
check("one on the server's own origin is",
      mcp_oauth.resource_metadata_urls("https://x.io/mcp", {"resource_metadata": "https://x.io/m"})
      == ["https://x.io/m"])
check("metadata is never fetched over plain http to another machine",
      mcp_oauth._get_json("http://169.254.169.254/latest/meta-data") is None)
try:
    mcp_oauth.login("http://example.invalid/mcp", {}, "", say=lambda t: None)
    check("a login to a plain-http server is refused", False)
except mcp_oauth.OAuthError as error:
    check("a login to a plain-http server is refused", "not https" in str(error), str(error))
saved = mcp_oauth._load()
saved["https://s.io/mcp"] = {"access_token": "acc-123456789", "client_secret": "cs-123456789"}
mcp_oauth._save(saved)
check("a stored client secret is hidden like the tokens",
      "cs-123456789" not in vault.redact("secret cs-123456789"))
saved["http://example.invalid/mcp"] = {"access_token": "plain-123456789"}
mcp_oauth._save(saved)
check("no token is sent over plain http",
      "Authorization" not in mcp_client.HTTPTransport({"url": "http://example.invalid/mcp"})._request_headers())
mcp_oauth.forget("https://s.io/mcp")
mcp_oauth.forget("http://example.invalid/mcp")
check("the callback listener gives up on a connection that sends nothing",
      0 < (mcp_oauth._Callback.timeout or 0) <= 30)
check("an SSE endpoint on another origin is refused",
      not mcp_client._same_origin("https://evil.io/post", "https://x.io/sse")
      and mcp_client._same_origin("https://x.io/post?s=1", "https://x.io/sse"))

print("\n--- ${user_config.NAME}: a key typed in at /mcp login ---")
state["valid"].add("typed-key")
spec = {"url": f"{BASE}/mcp", "headers": {"Authorization": "Bearer ${user_config.api_token}"}}
keyed = mcp_client.MCPServer("keyed", spec)
keyed.config_file = "/home/u/.aetheris/mcp.json"
check("names what it asks for", mcp_client.user_config_names(keyed.spec) == ["api_token"])
check("but not a name in a key, which is never filled in",
      mcp_client.user_config_names({"headers": {"${user_config.k}": "v"}}) == [])
check("without the key it does not connect", not keyed.connect())
check("and says which key and which command", keyed.error == "needs api_token - run /mcp login keyed",
      keyed.error)
mcp_oauth.set_user_config("keyed", keyed.config_file, {"api_token": "typed-key"})
check("with it, it connects", keyed.connect(), keyed.error)
keyed.close()
check("the key never sits in the spec", "typed-key" not in json.dumps(keyed.spec))
check("it is hidden from tool output", "typed-key" not in vault.redact("key typed-key here"))
from aetheris import config as cfg  # noqa: E402
cfg.SECRET_MIN_LENGTH, kept_min = 6, cfg.SECRET_MIN_LENGTH
mcp_oauth.set_user_config("short", keyed.config_file, {"api_token": "k7short"})
try:
    check("a key shorter than 8 is hidden once SECRET_MIN_LENGTH allows it",
          "k7short" not in vault.redact("key k7short here"))
finally:
    cfg.SECRET_MIN_LENGTH = kept_min
    mcp_oauth.forget_user_config("short", keyed.config_file)
cfg.SECRET_MIN_LENGTH = 40
try:
    check("raising SECRET_MIN_LENGTH never un-hides the harness's own keys",
          "typed-key" not in vault.redact("key typed-key here"))
finally:
    cfg.SECRET_MIN_LENGTH = kept_min
check("a name that says where, not what proves it, is not a secret",
      [n for n in ("server_url", "api_base", "client_id", "region", "URL", "api_token", "key",
                   "secret", "urlkey") if mcp_oauth.is_secret(n)]
      == ["api_token", "key", "secret", "urlkey"])
mcp_oauth.set_user_config("keyed", keyed.config_file, {"server_url": "https://plain.example/mcp"})
check("so its value is left visible in tool output",
      "https://plain.example/mcp" in vault.redact("at https://plain.example/mcp now"))
check("and storing it kept the key beside it",
      mcp_oauth.user_config("keyed", keyed.config_file).get("api_token") == "typed-key")
same_name = mcp_client.MCPServer("keyed", spec)
same_name.config_file = "/repo/.mcp.json"
check("another file's server of the same name is not given it", not same_name.connect())
check("logout forgets the key",
      mcp_oauth.forget_user_config("keyed", keyed.config_file)
      and not mcp_oauth.user_config("keyed", keyed.config_file))
import asyncio  # noqa: E402
import types  # noqa: E402
from aetheris import app  # noqa: E402
plain = mcp_client.MCPServer("moved", {"command": "moved-server"})
plain.config_file = keyed.config_file
mcp_oauth.set_user_config("moved", plain.config_file, {"api_token": "old-key"})
real_get, mcp_client.get_server = mcp_client.get_server, lambda name: plain
try:
    asyncio.run(app._cmd_mcp(None, "/mcp logout moved", "/mcp"))
finally:
    mcp_client.get_server = real_get
check("logout forgets a key whose ${user_config} has left the entry",
      not mcp_oauth.user_config("moved", plain.config_file))
both = mcp_client.MCPServer("both", {"url": f"{BASE}/mcp", "headers": {"X-Tenant": "${user_config.tenant}"}})
both.config_file = keyed.config_file
real_ask, app.connect._ask = app.connect._ask, lambda *args, **kwargs: "acme"
real_login = mcp_oauth.login
mcp_oauth.login = lambda *args, **kwargs: real_login(*args, **{**kwargs, "open_browser": browser})
mcp_client.get_server = lambda name: both
try:
    asyncio.run(app._cmd_mcp(types.SimpleNamespace(messages=[{"role": "system", "content": ""}]), "/mcp login both", "/mcp"))
finally:
    app.connect._ask, mcp_oauth.login, mcp_client.get_server = real_ask, real_login, real_get
check("one /mcp login stores the keys and then logs in, when the server wants both",
      both.state == "connected" and mcp_oauth.user_config("both", both.config_file) == {"tenant": "acme"},
      both.error)
both.close()
check("tokens stored by URL are untouched by the key store",
      set(mcp_oauth._load()) <= {mcp_oauth.USER_CONFIG, mcp_oauth.canonical(f"{BASE}/mcp")})

print("\n--- no text browser takes over the terminal ---")
check("over SSH with no display, nothing is opened",
      not mcp_oauth.browser_here({"SSH_CONNECTION": "1 2 3 4"}, "linux"))
check("nor on Linux with no display", not mcp_oauth.browser_here({}, "linux"))
check("nor on a Mac reached over SSH", not mcp_oauth.browser_here({"SSH_TTY": "/dev/pts/0"}, "darwin"))
check("but a desktop opens one", mcp_oauth.browser_here({"DISPLAY": ":0"}, "linux")
      and mcp_oauth.browser_here({}, "darwin") and mcp_oauth.browser_here({}, "win32"))

print("\n--- over SSH the address the browser ended on is pasted in ---")
real_here, mcp_oauth.browser_here = mcp_oauth.browser_here, lambda *a, **k: False
shown = []


def lands(text):
    """The person's browser, on another machine: it follows the login, then fails to load the callback."""
    address = next(line for text in reversed(shown) for line in text.splitlines() if line.startswith("http"))
    return requests.get(address, allow_redirects=False, timeout=10).headers["Location"]


try:
    mcp_oauth.login(f"{BASE}/mcp", {}, server.www_authenticate, say=shown.append, ask=lambda: lands(""))
    check("a pasted callback address finishes the login", mcp_oauth.has_login(f"{BASE}/mcp"))
    check("and the person is told to paste it", any("paste" in text.lower() for text in shown), str(shown))
    mcp_oauth.forget(f"{BASE}/mcp")
    try:
        mcp_oauth.login(f"{BASE}/mcp", {}, server.www_authenticate, say=shown.append, ask=lambda: "")
        check("a blank answer cancels", False)
    except mcp_oauth.OAuthError as error:
        check("a blank answer cancels", "cancel" in str(error) and not mcp_oauth.has_login(f"{BASE}/mcp"),
              str(error))
    try:
        mcp_oauth.login(f"{BASE}/mcp", {}, server.www_authenticate, say=shown.append,
                        ask=lambda: "http://127.0.0.1:1/callback?code=x&state=forged")
        check("a pasted address with another state is refused", False)
    except mcp_oauth.OAuthError as error:
        check("a pasted address with another state is refused", "state" in str(error), str(error))
finally:
    mcp_oauth.browser_here = real_here

print("\n--- a failure is one short line ---")
check("an HTTP error is its code, without the page it came with",
      mcp_client.short_error("HTTP 403 - <!DOCTYPE html><html>" + "x" * 1500) == "403")
check("an unreachable host says so",
      mcp_client.short_error("HTTPSConnectionPool(host='a.io', port=443): Max retries exceeded with url: /mcp "
                             "(Caused by NameResolutionError(...))") == "unreachable")
check("a timeout is one word", mcp_client.short_error("Read timed out. (read timeout=30)") == "timeout")
check("anything else is cut to one line", len(mcp_client.short_error("y" * 500 + "\nmore")) <= 80
      and "\n" not in mcp_client.short_error("a\nb"))
check("a needed login is a 401 and the command that gives it",
      mcp_client.short_error("needs a login - run /mcp login x") == "401 · /mcp login x")
check("a needed key keeps its name",
      mcp_client.short_error("needs tok - run /mcp login x") == "needs tok · /mcp login x")
detail = mcp_client.readable_error("HTTP 403 - <html><head><style>p{x:1}</style></head>"
                                   "<body><p>Access&nbsp;denied</p><script>evil()</script></body></html>")
check("the detail view reads an error page as text",
      "Access denied" in detail and "<" not in detail and "evil" not in detail
      and "x:1" not in detail and detail.startswith("HTTP 403"), detail)
trace = 'Traceback:\n  File "<stdin>", line 1, in <module>\nValueError: x < 2 and y > 3'
check("a traceback keeps its <module> and <stdin>", mcp_client.readable_error(trace) == trace,
      mcp_client.readable_error(trace))

import contextlib  # noqa: E402
import io  # noqa: E402
import types  # noqa: E402
from aetheris import app  # noqa: E402
failed = [types.SimpleNamespace(name="cloudflare", error="needs a login - run /mcp login cloudflare"),
          types.SimpleNamespace(name="github", error="HTTP 502 - <html>" + "z" * 3000)]
with contextlib.redirect_stdout(io.StringIO()) as out:
    app._report_mcp_problems(failed)
import re  # noqa: E402
shown = re.sub(r"\x1b\[[0-9;]*m", "", out.getvalue())
check("at start-up each failed server is one short line",
      "cloudflare mcp: 401 · /mcp login cloudflare" in shown and "github mcp: 502" in shown
      and "zzz" not in shown, shown)
check("and /mcp <name> is where the details are", "/mcp <name>" in shown, shown)

from aetheris import tui  # noqa: E402
page = types.SimpleNamespace(name="github", state="failed", info={}, source="project", transport=None,
                             spec={"url": "https://x"}, target="https://x", tools=[],
                             error="HTTP 502 - <html><body><h1>Bad gateway</h1><p>upstream "
                                   "refused</p></body></html>")
real_all, real_get = mcp_client.all_servers, mcp_client.get_server
mcp_client.all_servers, mcp_client.get_server = (lambda: [page]), (lambda name: page)
mcp_was, config.MCP_ENABLED = config.MCP_ENABLED, True
with contextlib.redirect_stdout(io.StringIO()) as out:
    tui._show_mcp()
overview = re.sub(r"\x1b\[[0-9;]*m", "", out.getvalue())
with contextlib.redirect_stdout(io.StringIO()) as out:
    tui._show_mcp("all", "github")
detail = re.sub(r"\x1b\[[0-9;]*m", "", out.getvalue())
offered = [row[0] for row in tui._dynamic("/mcp", "/mcp ")]
mcp_client.all_servers, mcp_client.get_server = real_all, real_get
config.MCP_ENABLED = mcp_was
check("typing /mcp and a space offers the servers by name", "/mcp github" in offered, str(offered))
check("/mcp keeps a failure to one line and points at /mcp <name>",
      "502" in overview and "/mcp github for details" in overview and "Bad gateway" not in overview,
      overview)
check("/mcp <name> shows the whole reason, as text",
      "Bad gateway" in detail and "upstream refused" in detail and "<h1>" not in detail, detail)

httpd.shutdown()
print()
if failures:
    print(f"{len(failures)} FAILURE(S): {failures}")
    sys.exit(1)
print("mcp oauth checks passed")
