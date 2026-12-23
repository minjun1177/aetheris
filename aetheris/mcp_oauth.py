"""OAuth for remote MCP servers that require it (MCP authorization, 2025-11-25).

A server that wants a login answers 401. `/mcp login <name>` then runs the
flow the specification lays out:

1. Protected Resource Metadata (RFC 9728): the URL from `WWW-Authenticate`'s
   `resource_metadata`, else the well-known URI at the endpoint's path, else
   at the root. Its `resource` must be the server we asked about.
2. Authorization Server Metadata (RFC 8414 / OpenID Connect Discovery), in the
   order the specification gives. No `S256` in
   `code_challenge_methods_supported` means no PKCE, and the flow stops.
3. A client: `oauth.client_id` from the server's config if the person
   registered one, else Dynamic Client Registration (RFC 7591).
4. Authorization code with PKCE, through the browser, back to a one-shot
   listener on 127.0.0.1. `resource` (RFC 8707) goes on both requests.

Tokens are kept in `~/.aetheris/mcp-oauth.json` (owner-only), keyed by the
server's canonical URL, refreshed when they expire or are refused. No tool may
read that file (`tools._names_the_key_file`), and the tokens are hidden from
every tool result (`vault.own`), exactly like the provider keys.
"""

import base64
import hashlib
import http.server
import json
import re
import os
import secrets
import sys
import threading
import time
import urllib.parse
import webbrowser

from aetheris import paths

TOKEN_PATH = paths.state("mcp-oauth.json")
CALLBACK_TIMEOUT = 300          # seconds to wait for the browser to come back
HTTP_TIMEOUT = 15
_lock = threading.Lock()


class OAuthError(Exception):
    pass


def canonical(url: str) -> str:
    """The server's URL as RFC 8707 names it: lower-case scheme and host, no fragment."""
    parts = urllib.parse.urlsplit(url.strip())
    path = parts.path.rstrip("/") if parts.path != "/" else ""
    return urllib.parse.urlunsplit((parts.scheme.lower(), parts.netloc.lower(), path,
                                    parts.query, ""))


# ---------------------------------------------------------------------------
# the token store
# ---------------------------------------------------------------------------

def _load() -> dict:
    try:
        with open(TOKEN_PATH, encoding="utf-8-sig") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _save(data: dict) -> None:
    from aetheris import atomic
    atomic.write_json(TOKEN_PATH, data, private=True)


def credentials() -> dict:
    """Every stored token and typed-in key, as {label: value} - for `vault.own` to hide."""
    found = {}
    data = _load()
    for url, entry in data.items():
        for key in ("access_token", "refresh_token", "client_secret"):
            if isinstance(entry, dict) and isinstance(entry.get(key), str):
                found[f"MCP_OAUTH {key} for {url}"] = entry[key]
    keyed = data.get(USER_CONFIG)
    for server, values in (keyed.items() if isinstance(keyed, dict) else ()):
        for name, value in (values.items() if isinstance(values, dict) else ()):
            if isinstance(value, str) and is_secret(name):
                found[f"MCP user_config.{name} for {server}"] = value
    return found


# ---------------------------------------------------------------------------
# keys typed in at `/mcp login`, for ${user_config.NAME} in a server's entry
# ---------------------------------------------------------------------------

# A top-level key no canonical URL can equal: those all carry "://".
USER_CONFIG = "user_config"

# Names whose values say where or who, not what proves it: `server_url`,
# `api_base`, `region`, `client_id`. Every other name is taken for a secret,
# so a key with an unexpected name is still masked and hidden.
_PLAIN_NAME = re.compile(r"(^|_)(url|uri|host|hostname|endpoint|domain|base|region|port|"
                         r"user|username|email|org|organization|project|workspace|"
                         r"team|tenant|account|id)$", re.I)


def is_secret(name: str) -> bool:
    """Whether a ${user_config.NAME} value is typed as **** and hidden from tool output."""
    return not _PLAIN_NAME.search(name)


def _user_entry(server: str, where: str) -> str:
    # The config file is part of the entry, so a repository's `.mcp.json` that
    # reuses a server's name is not handed the key typed for the user's one.
    return f"{server} @ {where}"


def user_config(server: str, where: str = "") -> dict:
    """The keys stored for `server` as defined in the file `where`, by name."""
    keyed = _load().get(USER_CONFIG)
    values = keyed.get(_user_entry(server, where)) if isinstance(keyed, dict) else None
    return values if isinstance(values, dict) else {}


def set_user_config(server: str, where: str, values: dict) -> None:
    with _lock:
        data = _load()
        keyed = data.get(USER_CONFIG)
        if not isinstance(keyed, dict):
            keyed = data[USER_CONFIG] = {}
        entry = keyed.get(_user_entry(server, where))
        keyed[_user_entry(server, where)] = {**(entry if isinstance(entry, dict) else {}), **values}
        _save(data)


def forget_user_config(server: str, where: str = "") -> bool:
    with _lock:
        data = _load()
        keyed = data.get(USER_CONFIG)
        gone = isinstance(keyed, dict) and keyed.pop(_user_entry(server, where), None) is not None
        if gone:
            _save(data)
    return gone


def has_login(url: str) -> bool:
    return canonical(url) in _load()


def forget(url: str) -> bool:
    with _lock:
        data = _load()
        gone = data.pop(canonical(url), None) is not None
        if gone:
            _save(data)
    return gone


def access_token(url: str) -> str:
    """A usable access token for `url`, refreshed first if it has expired; or ""."""
    entry = _load().get(canonical(url))
    if not isinstance(entry, dict):
        return ""
    if entry.get("expires_at") and time.time() > entry["expires_at"] - 30:
        return refresh(url)
    return entry.get("access_token", "")


def refresh(url: str) -> str:
    """Trade the refresh token for a new access token. "" when that is not possible."""
    key = canonical(url)
    with _lock:
        data = _load()
        entry = data.get(key)
        if not isinstance(entry, dict) or not entry.get("refresh_token"):
            return ""
        form = {"grant_type": "refresh_token", "refresh_token": entry["refresh_token"],
                "client_id": entry["client_id"], "resource": key}
        try:
            tokens = _token_request(entry["token_endpoint"], form, entry.get("client_secret", ""))
        except OAuthError:
            return ""
        data[key] = _entry(tokens, entry)
        _save(data)
        return data[key]["access_token"]


def _entry(tokens: dict, base: dict) -> dict:
    entry = dict(base)
    entry["access_token"] = tokens["access_token"]
    if tokens.get("refresh_token"):
        entry["refresh_token"] = tokens["refresh_token"]
    expires = tokens.get("expires_in")
    entry["expires_at"] = time.time() + float(expires) if expires else None
    return entry


# ---------------------------------------------------------------------------
# discovery
# ---------------------------------------------------------------------------

def parse_challenge(header: str) -> dict:
    """The parameters of a `WWW-Authenticate: Bearer k="v", ...` header."""
    found = {}
    for key, quoted, bare in re.findall(
            r'([A-Za-z_]+)\s*=\s*(?:"([^"]*)"|([^\s,]+))', header or ""):
        found[key.lower()] = quoted or bare
    return found


def _get_json(url: str, timeout: float = HTTP_TIMEOUT) -> dict | None:
    """A metadata document. Only from an address `_secure` accepts, and no
    redirect followed: these addresses come from the server, which must not be
    able to point this machine's requests at another one - or at plain http,
    where the endpoints it names could be swapped on the way."""
    import requests
    if not _secure(url):
        return None
    try:
        response = requests.get(url, timeout=timeout, headers={"Accept": "application/json"},
                                allow_redirects=False)
    except Exception:
        return None
    if response.status_code != 200:
        return None
    try:
        data = response.json()
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


def _secure(url: str) -> bool:
    """https, or http to this machine - nothing else may carry a login."""
    parts = urllib.parse.urlsplit(url or "")
    return parts.scheme == "https" or (
        parts.scheme == "http" and parts.hostname in ("localhost", "127.0.0.1", "::1"))


def _origin(url: str) -> tuple:
    parts = urllib.parse.urlsplit(url or "")
    return parts.scheme.lower(), (parts.hostname or "").lower(), parts.port


def resource_metadata_urls(url: str, challenge: dict) -> list:
    # Taken from the 401 only when it is on the server's own origin: anything
    # else would be a request this machine makes wherever the server says,
    # `http://169.254.169.254/...` included.
    if challenge.get("resource_metadata") and _origin(challenge["resource_metadata"]) == _origin(url):
        return [challenge["resource_metadata"]]
    parts = urllib.parse.urlsplit(url)
    root = f"{parts.scheme}://{parts.netloc}"
    path = parts.path.rstrip("/")
    urls = [f"{root}/.well-known/oauth-protected-resource{path}"] if path else []
    return urls + [f"{root}/.well-known/oauth-protected-resource"]


def server_metadata_urls(issuer: str) -> list:
    parts = urllib.parse.urlsplit(issuer)
    root = f"{parts.scheme}://{parts.netloc}"
    path = parts.path.rstrip("/")
    if not path:
        return [f"{root}/.well-known/oauth-authorization-server",
                f"{root}/.well-known/openid-configuration"]
    return [f"{root}/.well-known/oauth-authorization-server{path}",
            f"{root}/.well-known/openid-configuration{path}",
            f"{root}{path}/.well-known/openid-configuration"]


def discover(url: str, www_authenticate: str = "") -> tuple:
    """(protected resource metadata, authorization server metadata, scope)."""
    challenge = parse_challenge(www_authenticate)
    resource = None
    for candidate in resource_metadata_urls(url, challenge):
        resource = _get_json(candidate)
        if resource:
            break
    if not resource or not resource.get("authorization_servers"):
        raise OAuthError("the server publishes no OAuth protected resource metadata, "
                         "so there is no way to know where to log in")
    if resource.get("resource") and canonical(resource["resource"]) != canonical(url):
        raise OAuthError(f"the metadata is for {resource['resource']}, not {url}")
    issuer = resource["authorization_servers"][0]
    if not isinstance(issuer, str) or not _secure(issuer):
        raise OAuthError(f"the authorization server {issuer!r} is not https")
    server = None
    for candidate in server_metadata_urls(issuer):
        server = _get_json(candidate)
        if server:
            break
    if not server:
        raise OAuthError(f"no authorization server metadata found for {issuer}")
    if "S256" not in (server.get("code_challenge_methods_supported") or []):
        raise OAuthError(f"{issuer} does not offer PKCE (S256), so logging in is refused")
    for key in ("authorization_endpoint", "token_endpoint"):
        if not _secure(server.get(key, "")):
            raise OAuthError(f"{issuer}'s {key} is missing or not https")
    scope = challenge.get("scope") or " ".join(resource.get("scopes_supported") or [])
    return resource, server, scope


def register(server: dict, redirect_uri: str) -> dict:
    """Dynamic Client Registration (RFC 7591): a public client for this login."""
    import requests
    endpoint = server.get("registration_endpoint", "")
    if not _secure(endpoint):
        raise OAuthError("the authorization server has no registration endpoint - set "
                         "\"oauth\": {\"client_id\": \"...\"} for this server in mcp.json")
    body = {"client_name": "aetheris", "redirect_uris": [redirect_uri],
            "grant_types": ["authorization_code", "refresh_token"],
            "response_types": ["code"], "token_endpoint_auth_method": "none"}
    try:
        response = requests.post(endpoint, json=body, timeout=HTTP_TIMEOUT)
        data = response.json()
    except Exception as error:
        raise OAuthError(f"client registration failed: {error}")
    if response.status_code >= 400 or not data.get("client_id"):
        raise OAuthError(f"client registration was refused: {str(data)[:200]}")
    return data


def _token_request(endpoint: str, form: dict, client_secret: str = "") -> dict:
    import requests
    auth = (form["client_id"], client_secret) if client_secret else None
    try:
        response = requests.post(endpoint, data=form, auth=auth, timeout=HTTP_TIMEOUT,
                                 headers={"Accept": "application/json"})
        data = response.json()
    except Exception as error:
        raise OAuthError(f"the token request failed: {error}")
    if response.status_code >= 400 or not data.get("access_token"):
        raise OAuthError(f"the token request was refused: "
                         f"{data.get('error_description') or data.get('error') or response.status_code}")
    return data


# ---------------------------------------------------------------------------
# the login itself
# ---------------------------------------------------------------------------

def pkce_pair() -> tuple:
    verifier = secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest())
    return verifier, challenge.decode().rstrip("=")


class _Callback(http.server.BaseHTTPRequestHandler):
    # Per connection: a browser's preconnect that never sends a request would
    # otherwise hold `handle_request` - and the login's deadline - forever.
    timeout = 5

    def do_GET(self):
        query = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(self.path).query))
        if "code" not in query and "error" not in query:
            self.send_response(404)
            self.end_headers()
            return
        self.server.result = query
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.end_headers()
        self.wfile.write(b"Aetheris: login received. You can close this tab.")

    def log_message(self, *args):
        pass


def browser_here(env=None, platform: str = sys.platform) -> bool:
    """Whether a browser opened from here would show on the person's screen.

    Over SSH, or on Linux with no display, Python falls back to lynx or
    w3m, which takes over the terminal and wipes the address just printed.
    """
    env = os.environ if env is None else env
    if env.get("SSH_CONNECTION") or env.get("SSH_TTY"):
        # X forwarding draws the browser on the person's screen; nothing else does.
        return platform.startswith("linux") and bool(env.get("DISPLAY") or env.get("WAYLAND_DISPLAY"))
    if platform in ("win32", "darwin"):
        return True
    return bool(env.get("DISPLAY") or env.get("WAYLAND_DISPLAY"))


def from_pasted(text: str) -> dict | None:
    """The query of the callback address a person pasted, if it is one."""
    text = (text or "").strip()
    query = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(text).query or text))
    return query if "code" in query or "error" in query else None


def _wait(listener, deadline: float) -> None:
    while listener.result is None and not listener.done and time.time() < deadline:
        listener.handle_request()


def login(url: str, options: dict | None = None, www_authenticate: str = "",
          open_browser=None, say=print, ask=None) -> None:
    """Run the whole flow for the server at `url` and store its tokens.

    With no browser here (SSH), `ask()` takes the address the person's own
    browser ended on: the callback on 127.0.0.1, which their machine cannot load.
    """
    options = options or {}
    if open_browser is None and browser_here():
        open_browser = webbrowser.open
    if not _secure(url):
        raise OAuthError(f"{url} is not https, so a login token would cross the network "
                         "in the clear; it is not sent there")
    resource, server, scope = discover(url, www_authenticate)
    scope = options.get("scope") or scope
    listener = http.server.HTTPServer(("127.0.0.1", int(options.get("redirect_port") or 0)), _Callback)
    listener.result = None
    listener.done = False
    redirect_uri = f"http://127.0.0.1:{listener.server_address[1]}/callback"
    try:
        if options.get("client_id"):
            client = {"client_id": options["client_id"],
                      "client_secret": options.get("client_secret", "")}
        else:
            client = register(server, redirect_uri)
        verifier, challenge = pkce_pair()
        state = secrets.token_urlsafe(24)
        query = {"response_type": "code", "client_id": client["client_id"],
                 "redirect_uri": redirect_uri, "code_challenge": challenge,
                 "code_challenge_method": "S256", "state": state,
                 "resource": canonical(url)}
        if scope:
            query["scope"] = scope
        address = server["authorization_endpoint"]
        address += ("&" if "?" in address else "?") + urllib.parse.urlencode(query)
        listener.timeout = 1
        deadline = time.time() + CALLBACK_TIMEOUT
        if open_browser or ask is None:
            say(f"Open this address to log in{' (opening it in your browser now)' if open_browser else ''}:"
                f"\n{address}")
            try:
                if open_browser:
                    open_browser(address)
            except Exception:
                pass
            _wait(listener, deadline)
            answer = listener.result
        else:
            say(f"Open this address in a browser on your own computer to log in:\n{address}")
            say("When you have logged in, the browser lands on a 127.0.0.1 page that does not "
                "load. Copy that page's address and paste it here.")
            # A forwarded port still reaches the listener; whichever comes first wins.
            waiter = threading.Thread(target=_wait, args=(listener, deadline), daemon=True)
            waiter.start()
            try:
                pasted = ask() or ""
            finally:
                listener.done = True
                waiter.join(2)
            answer = listener.result or from_pasted(pasted)
            if answer is None:
                raise OAuthError("that address carries no login code" if pasted.strip()
                                 else "cancelled - no address was pasted")
    finally:
        listener.server_close()
    if answer is None:
        raise OAuthError(f"no login came back within {CALLBACK_TIMEOUT} seconds")
    if answer.get("state") != state:
        raise OAuthError("the login answer did not carry our state, so it was ignored")
    if "error" in answer:
        raise OAuthError(f"the login was refused: {answer.get('error_description') or answer['error']}")
    form = {"grant_type": "authorization_code", "code": answer["code"],
            "redirect_uri": redirect_uri, "client_id": client["client_id"],
            "code_verifier": verifier, "resource": canonical(url)}
    tokens = _token_request(server["token_endpoint"], form, client.get("client_secret", ""))
    base = {"client_id": client["client_id"], "token_endpoint": server["token_endpoint"]}
    if client.get("client_secret"):
        base["client_secret"] = client["client_secret"]
    with _lock:
        data = _load()
        data[canonical(url)] = _entry(tokens, base)
        _save(data)
