"""The values in `.env`, kept out of the model and pasted back in by the harness.

A `.env` file is the one file in a project whose *contents* are the secret. The
model has every reason to want it - it is where the database URL and the API
keys are - and no reason at all to want the values. It needs to know that
`STRIPE_KEY` exists and to be able to *use* it; the sixty characters after the
`=` are for the machine.

Which matters here more than in most places, because a value the model reads
does not stay read:

* it goes to the provider, so a hosted model means the key is now Anthropic's
  or OpenAI's problem too;
* it is written into `~/.aetheris/sessions/*.json` and stays there;
* the summariser may copy it into a `<SUMMARY>` that survives compression.

One `read_file` and the key is in three places it was never meant to be, none
of which the person watching would think to check.

So the harness reads the file and the model does not. What it is handed is

    STRIPE_KEY={{env:STRIPE_KEY}}

and when it sends that placeholder back - in a command, a URL, a header - the
harness puts the real value in on the way to the tool. The model can use a
secret it has never been told.

**What is filled in, and what is not.** `FILLED_IN` names it per tool, and the
rule behind the list is that a placeholder is expanded into what *runs* and
never into what is *saved*. `run_cmd` gets the real key because curl needs it;
`write_file` does not, because the alternative is the model being able to copy a
secret into a file by writing the placeholder and asking for it back. A
placeholder written to a file stays a placeholder, which is also exactly what
`.env.example` should contain.

**What is not covered.** A secret that is not in one of these files - typed
into the chat, invented by a command, pasted by the user - is not known here
and is not redacted. This narrows the biggest hole; it is not a guarantee, and
nothing here should be described to anybody as one.
"""

import base64
import json
import os
import re
import time
from urllib.parse import quote, quote_plus, urlsplit


# `{{env:NAME}}`. Braces because no shell, JSON encoder or markdown renderer
# does anything surprising with them, and a doubled pair does not occur in
# ordinary prose or code by accident.
PLACEHOLDER = "{{env:%s}}"
_PLACEHOLDER_PATTERN = re.compile(r"\{\{env:([A-Za-z_][A-Za-z0-9_]*)\}\}")

# Files whose values are treated as secret. `.env.example` and friends are the
# deliberate exception: they exist to be read, and their "values" are the
# placeholders somebody wrote by hand.
FILENAMES = (".env", ".env.local", ".env.development", ".env.production",
             ".env.test", ".envrc")
NEVER = ("example", "sample", "template", "dist", "default")
# `.env.ts` and the like are code that reads the environment, not a store of it.
_CODE_SUFFIXES = (".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs", ".py", ".rb", ".go",
                  ".rs", ".java", ".kt", ".sh", ".ps1", ".md", ".txt", ".lock")

# Credential files that are not `.env`: what in them is secret is hidden, as
# `[hidden: <file> <key>]`, and never filled back in - the model has a
# placeholder to *use* a `.env` value, and no use for a registry token or an
# SSH key at all. Their own programs (npm, twine, ssh, aws, gh) read them.
CREDENTIAL_FILES = ("credentials.json", ".npmrc", ".pypirc", ".netrc", "_netrc",
                    ".git-credentials", "hosts.yml")
PRIVATE_KEY_SUFFIXES = (".pem", ".key")
# The person's own, wherever the project is. `~/.ssh` is read by content: any
# file there holding a private key, whatever it is called.
HOME_FILES = ("~/.aws/credentials", "~/.npmrc", "~/.pypirc", "~/.netrc", "~/_netrc",
              "~/.git-credentials", "~/.docker/config.json", "~/.config/gh/hosts.yml")
HOME_KEY_DIR = "~/.ssh"

# Folders a project's own secrets are not in, and that are too big to look
# through on every tool result: dependencies, caches. (Not `build`, `dist` or
# `vendor`: a project's own `.env` is sometimes kept there.)
_SKIP_DIRS = {".git", ".hg", ".svn", "node_modules", ".venv", "venv", "__pycache__",
              ".tox", ".nox", ".mypy_cache", ".pytest_cache", ".ruff_cache", ".next",
              ".nuxt", ".cache", "site-packages", ".gradle", ".terraform", "bower_components"}
_WALK_DEPTH = 8
_WALK_DIRS = 5000           # breadth first, so a big folder cannot use the budget up alone
_WALK_TTL = 3.0             # seconds a walk's answer is used; a command or a write clears it
_MAX_LINES = 400            # of one quoted value: an unclosed quote does not take the file

# ...and neither is a value that is plainly not a secret, however long.
_NOT_SECRET = frozenset((
    "true", "false", "yes", "no", "on", "off", "none", "null", "nil",
    "development", "production", "localhost", "staging", "debug", "info",
    "warning", "error", "verbose", "disabled", "enabled",
))

# `KEY=value`, `export KEY=value`, `KEY: value`. A line without a name is not a
# setting. Names may hold `-` and `.` (only an identifier can be filled back in).
# The name may be quoted, and may start with a digit.
_LINE = re.compile(r"""^\s*(?:export\s+)?(?P<q>['"]?)(?P<name>[A-Za-z0-9_][A-Za-z0-9_.-]*)(?P=q)"""
                   r"""\s*[=:]\s*(?P<value>.*)$""")
_COMMENT = re.compile(r"(?<!\s)\s+#")       # the lookbehind keeps a run of spaces linear
_IDENTIFIER = re.compile(r"[A-Za-z_][A-Za-z0-9_]*$")

# Names that say a value is a credential. `AUTH` only as a word of its own:
# `GIT_AUTHOR_NAME` and `XAUTHORITY` are not.
_SECRET_NAME = re.compile(r"TOKEN|SECRET|PASSW(OR)?D|PASSPHRASE|API_?KEY|ACCESS_?KEY|"
                          r"PRIVATE_?KEY|CREDENTIAL|(^|_|-|\b)AUTH($|_|-|\b)|AUTHORIZATION|"
                          r"COOKIE|SESSION_?KEY", re.I)
_NOT_SECRET_SUFFIX = ("_SOCK", "_PATH", "_DIR", "_FILE", "_TYPE", "_ID", "_ADDRESS",
                      "_MODE", "_CLASS", "_DESKTOP", "_DOMAIN", "_NAME", "_URL_PATH")
# Keys of a credential JSON that name or locate an account rather than unlock it.
_PUBLIC_KEYS = {"type", "project_id", "private_key_id", "client_id", "client_email",
                "auth_uri", "token_uri", "auth_provider_x509_cert_url", "client_x509_cert_url",
                "universe_domain", "username", "user", "login", "email", "name", "host",
                "hostname", "url", "region", "account", "git_protocol", "endpoint"}

# Which arguments of which tool a placeholder is put back into. Read the way
# `tools._WRITES_FILES` is: the list *is* the rule, and a tool absent from it
# receives the placeholder unchanged.
#
# Everything here is consumed and thrown away. Nothing here writes a file.
FILLED_IN = {
    "run_cmd": ("command", "stdin"),
    "send_input": ("stdin",),
    "run_python": ("content", "stdin"),
    "call_api": ("url", "headers", "payload"),
    # Not `get_url`: it runs without an approval prompt, so a secret filled
    # into its URL would leave the machine without anybody being asked - one
    # line of prompt injection in a fetched page was enough. A request that
    # needs a key goes through `call_api`, which asks.
}

_cache: dict = {}           # path -> ((mtime, size, kind), [(name, value)])


def _cfg(name):
    from aetheris import config
    return getattr(config, name)


def enabled() -> bool:
    return bool(_cfg("SECRET_REDACT"))


# ---------------------------------------------------------------------------
# reading the files
# ---------------------------------------------------------------------------

def _worth_hiding(value: str) -> bool:
    """Whether a value is a secret rather than a word that happens to be here."""
    value = value.strip()
    if len(value) < max(1, int(_cfg("SECRET_MIN_LENGTH"))):
        return False
    if value.lower() in _NOT_SECRET:
        return False
    if value.startswith(("${", "$(")):
        return False            # a reference to a variable, not its value
    # A port, a timeout, a ratio - but not a long account or card number.
    return not re.fullmatch(r"-?\d{1,6}(\.\d+)?", value)


def _plainly_public(value: str) -> bool:
    """An address on this machine, an IP or a file path: not a secret unless named one."""
    import ipaddress
    try:
        ipaddress.ip_address(value)
        return True
    except ValueError:
        pass
    if value.startswith(("/", "./", "../", "~/")) and " " not in value:
        return True
    try:
        parts = urlsplit(value)
        return (bool(parts.scheme) and not parts.username and not parts.password
                and (parts.hostname or "") in ("localhost", "127.0.0.1", "0.0.0.0", "::1"))
    except ValueError:
        return False


def _key_like_a_path(name: str, value: str) -> bool:
    """`MASTER_KEY=/wj+lBw...`: one base64 key in 64 starts with a `/`."""
    return bool(re.search(r"(KEY|PASS|PWD|SALT)$", name, re.I) and re.fullmatch(r"[\w+/=\n-]+", value)
                and all(re.search(kind, value) for kind in ("[a-z]", "[A-Z]", "[0-9]")))


_ENDS = re.compile(r"\s*(#|$)")           # nothing, or a comment, is left of the line


def _closing(text: str, mark: str) -> int:
    """Where the quote `mark` closes in `text`, or -1. `\\\\" ` closes, `\\"` does not -

    unless it is the only one with the end of the line or a comment after it:
    in `'C:\\dir\\' # don't move` the backslash is just a backslash. For a `"`
    that ends its line it stays an escape, as the value may go on below.
    """
    at, escaped = text.find(mark), -1
    while at >= 0:
        slashes = at
        while slashes and text[slashes - 1] == "\\":
            slashes -= 1
        ends = _ENDS.match(text, at + 1)
        if not (at - slashes) % 2:
            return escaped if escaped >= 0 and not ends else at
        if ends and escaped < 0:
            escaped = at
        at = text.find(mark, at + 1)
    return escaped if mark != '"' else -1


def _opens(line: str, mark: str) -> bool:
    """Whether `line` is a setting of its own whose value opens with `mark`.

    Something has to follow the quote: `c2VjcmV0dGFpbA=" # prod` is the last
    line of a base64 value, and its quote the closing one.
    """
    setting = _LINE.match(line)
    return (bool(setting) and setting["value"].startswith(mark)
            and not _ENDS.match(setting["value"], 1))


def _env_values(text: str) -> list:
    """[(name, value)] of the secrets in an env file's text.

    A quoted value is read to its closing quote - on the same line, with
    `# a comment` after it, or several lines on (a PEM key, as dotenv allows),
    but not past `_MAX_LINES`: an unclosed quote does not swallow the file.
    The lines such a value runs over are read as settings too, so a stray
    quote cannot hide the secrets between it and the next one: those named as
    a setting is, under a name that is not one (`KEY in OTHER`) - they are
    hidden, never what `{{env:KEY}}` is filled in with.
    """
    found, between = [], []
    lines = text.splitlines()
    at = 0
    while at < len(lines):
        line = lines[at].strip()
        at += 1
        if not line or line.startswith("#"):
            continue
        matched = _LINE.match(line)
        if not matched:
            continue
        name, raw = matched["name"], matched["value"].strip()
        mark = raw[:1]
        if mark and mark in "'\"`":
            end = _closing(raw[1:], mark)
            if end >= 0:
                value = raw[1:1 + end]
            else:
                parts, start = [raw[1:]], at
                while at < len(lines) and at - start < _MAX_LINES:
                    following = lines[at].rstrip()
                    if _opens(following, mark):     # the next setting's quote, not this one's
                        at, parts = start, [raw[1:].removesuffix(mark)]
                        break
                    at += 1
                    end = _closing(following, mark)
                    if end >= 0:
                        parts.append(following[:end])
                        break
                    parts.append(following)
                else:
                    at = start          # never closed: one line, and read on from there
                    parts = [raw[1:].removesuffix(mark)]
                value = "\n".join(parts)
                between += [(f"{inner} in {name}", hidden)
                            for inner, hidden in _env_values("\n".join(lines[start:at]))
                            if inner == inner.upper() or _SECRET_NAME.search(inner)]
            value = value.replace("\\" + mark, mark)
        else:
            value = _COMMENT.split(raw, maxsplit=1)[0].strip()
            # Node ends it at a `#` with no space before it as well. Hidden too,
            # under a name of its own - but not a plain word (`postgres#2024`).
            head = value.split("#", 1)[0]
            if head != value and "://" not in value and re.search(r"\d", head) and _worth_hiding(head):
                between.append((f"{name} up to its #", head))
        if _worth_hiding(value) and (_SECRET_NAME.search(name) or not _plainly_public(value)
                                     or _key_like_a_path(name, value)):
            found.append((name, value))
    return found + between


def _unquote(value: str) -> str:
    value = value.strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
        return value[1:-1]
    return _COMMENT.split(value, maxsplit=1)[0].strip() if value[:1] not in "\"'" else value


def _credential_values(path: str, text: str) -> list:
    """[(label, value)] of the secrets in a credential file that is not an env file."""
    base = os.path.basename(path)
    lowered = base.lower()
    found = []

    def keep(label: str, value) -> None:
        if isinstance(value, str) and _worth_hiding(value):
            found.append((f"{base} {label}", value))

    if lowered.endswith(".json"):
        try:
            data = json.loads(text)
        except ValueError:
            data = None
        if data is not None:
            def walk(value, key=""):
                if isinstance(value, dict):
                    for inner, item in value.items():
                        walk(item, str(inner))
                elif isinstance(value, list):
                    for item in value:
                        walk(item, key)
                elif key.lower() not in _PUBLIC_KEYS:
                    keep(key or "value", value)
            walk(data)
            return found
    if "PRIVATE KEY-----" in text:
        body = "\n".join(line for line in text.splitlines() if "-----" not in line).strip()
        keep("private key", body)
        return found
    if lowered.startswith("id_"):
        return found            # `id_utils.py` is code; an SSH key was read just above
    if lowered in (".netrc", "_netrc"):
        import shlex
        try:
            words = shlex.split(text, comments=True)
        except ValueError:
            words = text.split()
        machine = "default"
        for at, word in enumerate(words[:-1]):
            if word == "machine":
                machine = words[at + 1]
            elif word in ("password", "account"):
                keep(f"{machine} {word}", words[at + 1])
        return found
    if lowered == ".git-credentials":
        from urllib.parse import unquote
        for line in text.splitlines():
            try:
                parts = urlsplit(line.strip())
            except ValueError:
                continue
            host = parts.hostname or "?"
            if parts.password:
                keep(f"{host} password", unquote(parts.password))
            elif parts.username:            # a token given as the user name
                keep(f"{host} token", unquote(parts.username))
        return found
    # .npmrc, .pypirc, ~/.aws/credentials, gh's hosts.yml: `key = value` or
    # `key: value`, and only the keys that say they hold a credential - a user
    # name or an access key id is how the secret is looked up, not the secret.
    section = ""
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith(("#", ";")):
            continue
        if stripped.startswith("[") and stripped.endswith("]"):
            section = stripped[1:-1].strip()
            continue
        # `=` where there is one (`//registry/:_authToken=...` has a `:` in its
        # key); `key: value` (YAML, .pypirc) where there is not.
        key, sign, value = stripped.partition("=") if "=" in stripped else stripped.partition(":")
        if not sign:
            continue
        key = key.strip()
        short = key.rsplit(":", 1)[-1]
        if _SECRET_NAME.search(short) and not re.search(r"_ID$|USER", short, re.I):
            keep(" ".join(part for part in (section and f"[{section}]", key) if part),
                 _unquote(value))
    return found


def _decoded(raw: bytes) -> str:
    """A file's text: UTF-8 (BOM or not), or UTF-16 when it says so."""
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        return raw.decode("utf-16", errors="replace")
    return raw.decode("utf-8-sig", errors="replace")


def _read(path: str, env: bool = True) -> list:
    """One secret file as [(name, value)]. Cached against its size and mtime."""
    try:
        stamp = os.stat(path)
        key = (stamp.st_mtime_ns, stamp.st_size, env)
    except OSError:
        _cache.pop(path, None)
        return []
    cached = _cache.get(path)
    if cached and cached[0] == key:
        return cached[1]
    try:
        with open(path, "rb") as handle:
            text = _decoded(handle.read(4_000_000))
        found = _env_values(text) if env else _credential_values(path, text)
    except OSError:
        found = []
    _cache[path] = (key, found)
    return found


def _is_env_name(name: str) -> bool:
    lowered = name.lower()
    if any(word in lowered for word in NEVER) or lowered.endswith(_CODE_SUFFIXES):
        return False
    extra = [n.lower() for n in _cfg("SECRET_FILES") if isinstance(n, str)]
    return (lowered in FILENAMES or lowered in extra or lowered.startswith(".env")
            or (lowered.endswith(".env") and len(lowered) > 4))


def _is_credential_name(name: str) -> bool:
    lowered = name.lower()
    if lowered.endswith(".pub"):
        return False
    return (lowered in CREDENTIAL_FILES or lowered.endswith(PRIVATE_KEY_SUFFIXES)
            or lowered.startswith("id_"))


_walked: dict = {}          # (root, skip) -> (when, [(path, is_env)])
_watched: list = []         # secret files outside the workspace that a tool named


def forget_walk() -> None:
    """Look again on the next call: a command or a write may have made a secret file."""
    _walked.clear()


def _under(root: str, folder: str) -> str:
    """`folder` as a walk from `root` comes to it, "" when it is `root` itself.

    git resolves the root it reports, and the working directory is as it was
    given: through a link, or on Windows by an 8.3 name (`RUNNER~1`).
    """
    try:
        inside = os.path.relpath(os.path.realpath(folder), os.path.realpath(root))
    except ValueError:                  # another drive
        inside = folder
    return "" if inside == os.curdir else os.path.normcase(os.path.join(root, inside))


def _find_secret_files(root: str, skip: str = "") -> list:
    """The secret files under `root`, nearest first, skipping dependencies and caches.

    Breadth first: a big folder near the top cannot use the whole budget and
    leave a sibling's `.env` unread. `skip` is a folder already looked through,
    as `_under` spells it.
    """
    now = time.monotonic()
    cached = _walked.get((root, skip))
    if cached and now - cached[0] < _WALK_TTL:
        return cached[1]
    found, queue, seen = [], [(root, 0)], 0
    while queue and seen < _WALK_DIRS:
        directory, depth = queue.pop(0)
        seen += 1
        try:
            entries = sorted(os.scandir(directory), key=lambda entry: entry.name)
        except OSError:
            continue
        for entry in entries:
            try:
                if entry.is_dir(follow_symlinks=False):
                    if depth < _WALK_DEPTH and entry.name not in _SKIP_DIRS \
                            and os.path.normcase(entry.path) != skip:
                        queue.append((entry.path, depth + 1))
                elif _is_env_name(entry.name):
                    found.append((entry.path, True))
                elif _is_credential_name(entry.name):
                    found.append((entry.path, False))
            except OSError:
                continue
    _walked[(root, skip)] = (now, found)
    return found


def watch(arguments) -> None:
    """Remember a secret file a tool call names, though it is outside the workspace.

    `read_file ../other/.env` read a file no walk of this project finds.
    """
    if not isinstance(arguments, dict):
        return
    for key in ("filepath", "path", "file_path", "src", "dst", "dirpath"):
        value = arguments.get(key)
        if not isinstance(value, str) or not value.strip():
            continue
        name = os.path.basename(value.strip())
        if not (_is_env_name(name) or _is_credential_name(name)):
            continue
        path = os.path.abspath(os.path.expanduser(value.strip()))
        if path not in [p for p, _ in _watched]:
            _watched.append((path, _is_env_name(name)))
            del _watched[:-50]


def _home_files() -> list:
    found = [os.path.expanduser(h) for h in HOME_FILES]
    keys = os.path.expanduser(HOME_KEY_DIR)
    try:
        found += [entry.path for entry in os.scandir(keys)
                  if entry.is_file() and not entry.name.endswith(".pub")
                  and entry.name not in ("known_hosts", "known_hosts.old", "config",
                                         "authorized_keys")]
    except OSError:
        pass
    return [path for path in found if os.path.isfile(path)]


def files(env: bool = True) -> list:
    """The secret files this workspace has, nearest first.

    `env=True`: the `.env` kind, whose values can be filled back in. False: the
    credential files, the person's own in their home folder among them.
    """
    here = os.path.abspath(os.getcwd())
    root = here
    try:
        from aetheris import git_ops
        root = os.path.abspath(git_ops.repo_root(here) or here)
    except Exception:
        pass
    # The top of the workspace is looked at every time, not from the walk's
    # cache: a `.env` an editor made a moment ago is hidden from the first read.
    fresh = []
    for directory in dict.fromkeys((here, root)):
        try:
            names = sorted(os.listdir(directory))
        except OSError:
            continue
        fresh += [(os.path.join(directory, name), _is_env_name(name)) for name in names
                  if _is_env_name(name) or _is_credential_name(name)]
    found, seen = [], set()
    beside = _under(root, here)         # `here`, when there is more of the repository than it
    for path, is_env in (fresh + _find_secret_files(here)
                         + (_find_secret_files(root, skip=beside) if beside else [])
                         + _watched):
        key = os.path.normcase(path)
        if is_env == env and key not in seen and os.path.isfile(path):
            seen.add(key)
            found.append(path)
    if not env:
        for path in _home_files():
            if os.path.normcase(path) not in seen:
                seen.add(os.path.normcase(path))
                found.append(path)
    return found


def known() -> dict:
    """The `.env` secrets as {name: value}, the nearest file's value for a name.

    What a placeholder is filled in with. Every value is hidden (`env_values`).
    """
    if not enabled():
        return {}
    merged = {}
    for name, value in env_values():
        if _IDENTIFIER.match(name):
            merged.setdefault(name, value)
    return merged


def env_values() -> list:
    """[(name, value)] for every `.env` value in every file - the same name in
    several files (`apps/*/.env`) is several values, each of them hidden."""
    if not enabled():
        return []
    pairs = []
    for path in files():
        pairs += [pair for pair in _read(path) if pair not in pairs]
    return pairs


def credentials() -> list:
    """[(label, value)] for every credential-file secret. Hidden, never filled in."""
    if not enabled():
        return []
    pairs = []
    for path in files(env=False):
        pairs += [pair for pair in _read(path, env=False) if pair not in pairs]
    return pairs


def names() -> list:
    return sorted(known())


# ---------------------------------------------------------------------------
# out to the model, and back
# ---------------------------------------------------------------------------

# How one of the harness's own keys reads once it is hidden. Deliberately not
# `{{env:...}}`: that form is filled back in by `restore`, and the model has no
# use for the key that pays for it - only a way to send it somewhere.
OWN = "[hidden: %s]"


def own() -> dict:
    """The harness's own credentials, as {label: value}.

    Provider API keys, saved or from the environment, and the Attacca
    credential among them. Not `.env` values, and not switched off by
    `SECRET_REDACT`: that setting is about the project's secrets, which the
    model may need to use; these are the harness's, which it never does.
    """
    try:
        from aetheris import providers
        found = providers.credentials()
    except Exception:
        found = {}
    try:
        from aetheris import mcp_oauth
        found = {**found, **mcp_oauth.credentials()}
    except Exception:
        pass
    # The same floor as a `.env` value: shorter is a word like "dev", and
    # hiding it would rewrite every tool result that mentions it. Lowered by
    # the setting, never raised past 8: these keys are hidden whatever it says.
    shortest = max(1, min(int(_cfg("SECRET_MIN_LENGTH")), 8))
    return {label: value for label, value in found.items() if len(value) >= shortest}


def environment_secrets() -> dict:
    """{"$NAME": value} for the credentials in this process's environment.

    `run_cmd` keeps them - `gh` needs GH_TOKEN, `aws` its keys - but its output
    does not: `env` printed every one of them into the conversation. The
    suffixes are the names that only look like one: a socket path, a session
    id, a display type, a domain, a name.
    """
    found = {}
    for name, value in os.environ.items():
        if not _SECRET_NAME.search(name) or name.upper().endswith(_NOT_SECRET_SUFFIX):
            continue
        if _worth_hiding(value):
            found[f"${name}"] = value
    return found


def hide_own(text):
    """Replace the harness's own keys, and the environment's, in `text`.

    Never put back by `restore`. An environment credential is named as the
    variable, so a command that needs it says `$GH_TOKEN` and the shell, not
    the model, supplies the value.
    """
    if not isinstance(text, str) or not text:
        return text
    hidden = {**environment_secrets(), **own()}
    for label, value in sorted(hidden.items(), key=lambda item: -len(item[1])):
        if value in text:
            text = text.replace(value, OWN % label)
    return text


def _base64_forms(raw: bytes) -> list:
    """`raw` base64'd as it would read inside a longer encoded string.

    Encoding works in 3-byte groups, so the same value encodes three ways
    depending on where it starts - an HTTP Basic header is `user:` then the
    secret. For each start, the characters that depend on the value alone:
    the groups that straddle its ends are left out.
    """
    forms = []
    for offset in range(3):
        coded = base64.b64encode(b"\0" * offset + raw).decode("ascii")
        whole = coded.rstrip("=")
        lead = 4 if offset else 0
        forms.append(whole[lead:])
        forms.append(whole[lead:len(whole) - (len(whole) % 4 or 4)])
        if not offset:
            forms.append(coded)
    return forms


def _variants(value: str) -> list:
    """The forms a value is printed in besides itself, each worth hiding.

    A value appears URL-encoded in a connection string or a curl line, JSON-
    escaped in a config dump, base64'd by `| base64` or an HTTP Basic header,
    and - over several lines - a line at a time. Matched only as itself, each
    of those went out whole. Not every transformation can be listed
    (reversed, split, hashed); what covers those is not running the command
    (`SECRET_USE`).
    """
    forms = [value]
    for text in (value, value.replace("\\n", "\n") if "\\n" in value else ""):
        if text and "\n" in text:
            forms += [line.strip() for line in text.splitlines()[:_MAX_LINES]
                      if "-----" not in line]
            forms.append(text.replace("\n", "\\n"))
    forms += [quote(value, safe=""), quote(value), quote_plus(value), json.dumps(value)[1:-1]]
    # As the file spells it, and as readers do that take `\\\\` for one backslash.
    forms += [value.replace("'", "\\'"), re.sub(r"\\(.)", r"\1", value)]
    encoded = value.encode("utf-8", "surrogatepass")
    forms += _base64_forms(encoded) + _base64_forms(encoded + b"\n")[:1]
    shortest = max(8, int(_cfg("SECRET_MIN_LENGTH")))
    # The value itself always: `_worth_hiding` judged it, by a floor set below 8 too.
    return [form for form in dict.fromkeys(forms) if form == value or len(form) >= shortest]


def _url_password(value: str) -> str:
    """The password inside a URL-shaped value (`postgres://user:pass@host`), decoded."""
    if "://" not in value or "@" not in value:
        return ""
    try:
        from urllib.parse import unquote
        password = urlsplit(value).password or ""
    except ValueError:
        return ""
    password = unquote(password)
    return password if _worth_hiding(password) else ""


def _ordinary(name: str, value: str) -> bool:
    """A word or two under a name that says nothing of a secret: `SERVICE=payments`."""
    word = r"([a-z]{1,15}|[A-Z][a-z]{1,14}|[A-Z]{1,15})"
    return (not _SECRET_NAME.search(name) and not re.search(r"KEY|PASS|PWD|SALT|PIN|SEED|CODE", name, re.I)
            and bool(re.fullmatch(rf"{word}([._-]{word}){{0,2}}", value)))


_needle_cache: dict = {"key": None, "needles": [], "pattern": None, "lookup": {}, "telling": None}


def _needles() -> list:
    """(text, replacement, name) for every project secret in every form, longest first."""
    env, creds = env_values(), credentials()
    key = (tuple(env), tuple(creds), int(_cfg("SECRET_MIN_LENGTH")))
    if _needle_cache["key"] != key:
        fillable = known()
        needles, telling = [], set()        # `telling`: all but the ordinary words
        for name, value in env:
            # The nearest value of a name is its placeholder; another file's
            # value of the same name is hidden as well, under a label.
            replacement = (PLACEHOLDER % name if fillable.get(name) == value
                           else OWN % (f"{name} (another .env)" if name in fillable else name))
            needles += [(form, replacement, name) for form in _variants(value)]
            if not _ordinary(name, value):
                telling.update(_variants(value))
            password = _url_password(value)
            if password:
                # Printed decoded by whatever connects with it. Not as the
                # placeholder: filled back in there, it would be the whole URL.
                needles += [(form, OWN % f"{name} password", name) for form in _variants(password)]
                telling.update(_variants(password))
        for label, value in creds:
            needles += [(form, OWN % label, label) for form in _variants(value)]
            telling.update(_variants(value))
        needles.sort(key=lambda needle: -len(needle[0]))
        lookup = {}
        for text, replacement, _ in needles:
            lookup.setdefault(text, replacement)
        pattern = re.compile("|".join(re.escape(text) for text in lookup)) if lookup else None
        apart = [re.escape(text) for text in lookup if text in telling]
        _needle_cache.update(key=key, needles=needles, pattern=pattern, lookup=lookup,
                             telling=re.compile("|".join(apart)) if apart else None)
    return _needle_cache["needles"]


def redact(text, words: bool = True):
    """Replace every known secret in `text`, in any form it is known in.

    `words` False leaves an ordinary word that a `.env` also holds (`_ordinary`).

    A `.env` value becomes the placeholder for its name; a credential file's
    becomes `[hidden: <file> <key>]`. Longest first, so a value that contains
    another - a URL holding a password - is replaced whole. One pass of one
    pattern, however many secrets there are.

    The harness's own keys go first and go always (`hide_own`), whatever
    `SECRET_REDACT` says: `cat ~/.aetheris/providers.json`, `env`, a grep over
    the home directory - whatever a tool printed, the key is not in it.
    """
    if not isinstance(text, str) or not text:
        return text
    text = hide_own(text)
    _needles()
    pattern, lookup = _needle_cache["pattern" if words else "telling"], _needle_cache["lookup"]
    if pattern is None:
        return text
    return pattern.sub(lambda match: lookup[match.group(0)], text)


_clean: dict = {"key": None, "seen": set()}     # what `hide_in` has been over already


def hide_in(messages: list) -> None:
    """Hide every known secret in a conversation, in place, before it is sent.

    The one door out. Tool results are redacted as they are made, but plenty
    else is put into a conversation - an instructions file that imports `.env`,
    a failed test's output with its locals, a diff to review - and each of them
    was once a way past. In place, so the session file does not keep it either.
    What the person typed is in here too, so an ordinary word in it stays one.
    """
    hidden = {**environment_secrets(), **own()}
    _needles()
    key = (_needle_cache["key"], tuple(sorted(hidden.items())))
    seen = _clean["seen"]
    if _clean["key"] != key or len(seen) > 5000:
        _clean["key"] = key
        seen.clear()
    for message in messages:
        content = message.get("content") if isinstance(message, dict) else None
        if isinstance(content, str) and hash(content) not in seen:
            redacted = redact(content, words=False)
            if redacted != content:
                message["content"] = redacted
            seen.add(hash(redacted))


def stand_ins() -> list:
    """Every text that stands for a secret here: placeholders, and `redact`'s labels."""
    _needles()
    return list(dict.fromkeys([*(PLACEHOLDER % name for name in known()),
                               *_needle_cache["lookup"].values(),
                               *(OWN % label for label in {**environment_secrets(), **own()})]))


def held(text: str) -> int:
    """How many times `text` holds a secret, in any form."""
    _needles()
    pattern = _needle_cache["pattern"]
    return (sum(1 for _ in pattern.finditer(text)) if pattern else 0) + sum(
        text.count(value) for value in {**environment_secrets(), **own()}.values())


def secrets_in(text) -> list:
    """The names of the secrets `text` holds, in any form - the harness's own included."""
    if not isinstance(text, str) or not text:
        return []
    named = [name for needle, _, name in _needles() if needle in text]
    named += [label for label, value in {**environment_secrets(), **own()}.items()
              if value in text]
    return sorted(set(named))


def restore(text):
    """Put the real values back where the model wrote a placeholder."""
    if not isinstance(text, str) or "{{env:" not in text:
        return text
    secrets = known()

    def swap(match):
        name = match.group(1)
        return secrets.get(name, match.group(0))

    return _PLACEHOLDER_PATTERN.sub(swap, text)


def _walk(value, change):
    """Apply `change` to every string inside a JSON-shaped value."""
    if isinstance(value, str):
        return change(value)
    if isinstance(value, list):
        return [_walk(item, change) for item in value]
    if isinstance(value, dict):
        return {key: _walk(item, change) for key, item in value.items()}
    return value


def fill_in(tool: str, arguments: dict) -> dict:
    """The arguments a tool actually runs with, placeholders expanded.

    A copy: the caller's dict is what is displayed, committed and written into
    the conversation, and it must keep saying `{{env:NAME}}`. Only the copy
    handed to the handler carries the value.
    """
    keys = FILLED_IN.get(tool)
    if not keys or not enabled() or not isinstance(arguments, dict):
        return arguments
    filled = dict(arguments)
    for key in keys:
        if key in filled:
            filled[key] = _walk(filled[key], restore)
    return filled


def filled_names(tool: str, arguments: dict) -> list:
    """The `.env` secrets this call would have filled in when it runs."""
    keys = FILLED_IN.get(tool)
    if not keys or not enabled() or not isinstance(arguments, dict):
        return []
    secrets = known()
    return [name for name in used_in({key: arguments[key] for key in keys if key in arguments})
            if name in secrets]


def is_env_file(path: str) -> bool:
    """Whether `path` names a file of the `.env` kind (not `.env.example`)."""
    return _is_env_name(os.path.basename(path or ""))


# Calls refused under `SECRET_USE`, as the model made them (placeholders, not
# values), for `/secrets` to show and to run once the person says so.
_skipped: list = []
_approved: list = []


def skip(tool: str, arguments: dict, names: list, why: str) -> int:
    """List a call that was not run. Returns its number in `/secrets`."""
    _skipped.append({"tool": tool, "arguments": arguments, "names": list(names),
                     "why": why, "when": time.time()})
    del _skipped[:-50]
    return len(_skipped)


def skipped() -> list:
    return list(_skipped)


def put_back(number: int, item: dict) -> None:
    """List `item` again at `number`: it was taken off to run, and did not."""
    _skipped.insert(number - 1, item)


def forget_skipped(number: int = 0):
    """Take call `number` (1-based) off the list and return it; 0 clears the list."""
    if not number:
        _skipped.clear()
        return None
    if 1 <= number <= len(_skipped):
        return _skipped.pop(number - 1)
    return None


def _call_key(tool: str, arguments: dict) -> tuple:
    return tool, json.dumps(arguments, sort_keys=True, default=str)


def approve_once(tool: str, arguments: dict) -> None:
    """The person approved exactly this call (`/secrets run`): its next run goes ahead."""
    _approved.append(_call_key(tool, arguments))


def forget_approval(tool: str, arguments: dict) -> bool:
    """Drop an approval its call never used - a rule or a guard refused it first.
    Whether there was one."""
    key = _call_key(tool, arguments)
    unused = key in _approved
    while key in _approved:
        _approved.remove(key)
    return unused


def approved_now(tool: str, arguments: dict) -> bool:
    key = _call_key(tool, arguments)
    if key in _approved:
        _approved.remove(key)
        return True
    return False


def used_in(arguments: dict) -> list:
    """The placeholder names a call carries, for the approval prompt to name."""
    if not isinstance(arguments, dict):
        return []
    found = []

    def note(text):
        for match in _PLACEHOLDER_PATTERN.finditer(text):
            if match.group(1) not in found:
                found.append(match.group(1))
        return text

    _walk(arguments, note)
    return found


# ---------------------------------------------------------------------------
# what the model is told
# ---------------------------------------------------------------------------

def prompt_section() -> str:
    """The paragraph that stops the model trying to "fix" a placeholder.

    Without it a model reads `KEY={{env:KEY}}`, decides the file is broken, and
    helpfully writes what it imagines the real value to be over the top.
    """
    if not enabled():
        return ""
    listed = names()
    if not listed:
        return ""
    return (
        "\n### SECRETS:\n"
        "This project has a .env file. You are shown the names in it and never "
        "the values: every value reads as `{{env:NAME}}`. That is not a broken "
        "file and not a placeholder somebody forgot to fill in - it is the real "
        "value, hidden from you and from the conversation.\n"
        f"Available: {', '.join(listed)}\n"
        "To use one, write `{{env:NAME}}` where the value would go in a "
        "`run_cmd`, `run_python` or `call_api` call (never `get_url`) - the harness "
        "puts the real value in as it runs, so the command works and you still "
        "never see it. It is NOT filled in when writing a file, so a "
        "placeholder written to a file stays a placeholder.\n"
        "Never guess a value, never ask the user to paste one, and never try to "
        "read one out of a file another way.\n"
    )
