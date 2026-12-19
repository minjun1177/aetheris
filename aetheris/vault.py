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

# Credential files that are not `.env`: what in them is secret is hidden, as
# `[hidden: <file> <key>]`, and never filled back in - the model has a
# placeholder to *use* a `.env` value, and no use for a registry token or an
# SSH key at all. Their own programs (npm, twine, ssh, aws) read them.
CREDENTIAL_FILES = ("credentials.json", ".npmrc", ".pypirc", ".netrc", "_netrc",
                    ".git-credentials")
PRIVATE_KEYS = ("id_rsa", "id_dsa", "id_ecdsa", "id_ed25519")     # not their `.pub`
PRIVATE_KEY_SUFFIX = ".pem"
# The person's own, wherever the project is.
HOME_FILES = ("~/.aws/credentials", "~/.npmrc", "~/.pypirc", "~/.netrc", "~/_netrc",
              "~/.git-credentials", "~/.ssh/id_rsa", "~/.ssh/id_dsa", "~/.ssh/id_ecdsa",
              "~/.ssh/id_ed25519")

# Folders a project's own secrets are not in, and that are too big to look
# through on every tool result: dependencies, builds, caches.
_SKIP_DIRS = {".git", ".hg", ".svn", "node_modules", ".venv", "venv", "__pycache__",
              ".tox", ".nox", ".mypy_cache", ".pytest_cache", ".ruff_cache", "dist",
              "build", "target", "vendor", ".next", ".nuxt", ".cache", "site-packages",
              ".gradle", ".terraform", "bower_components"}
_WALK_DEPTH = 6             # apps/api/config/.env is three; six is room to spare
_WALK_DIRS = 5000           # and a tree bigger than this is not walked further
_WALK_TTL = 3.0             # seconds a walk's answer below the top is used before looking again

# ...and neither is a value that is plainly not a secret, however long.
_NOT_SECRET = frozenset((
    "true", "false", "yes", "no", "on", "off", "none", "null", "nil",
    "development", "production", "localhost", "staging", "debug", "info",
    "warning", "error", "verbose", "disabled", "enabled",
))

# `KEY=value`, `export KEY=value`, `KEY: value`. Quotes are stripped, and a
# line without a name is not a setting.
_LINE = re.compile(r"""^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*[=:]\s*(.*)$""")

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

_cache: dict = {}           # path -> (mtime, size, {name: value})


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
    try:
        float(value)
        return False            # a number is a port or a timeout, not a key
    except ValueError:
        return True


def _unquote(value: str) -> str:
    value = value.split(" #", 1)[0].strip() if not value.startswith(("'", '"')) else value.strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
        return value[1:-1]
    return value


def _env_values(text: str) -> dict:
    """{name: value} of the secrets in an env file's text.

    A quoted value may run over several lines - a PEM key, as dotenv allows -
    and is read to its closing quote. Read a line at a time it was only its
    first line, `"-----BEGIN PRIVATE KEY-----`, and the key itself went out.
    """
    found = {}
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
        raw = matched.group(2).strip()
        quote_mark = raw[:1]
        if quote_mark in ("'", '"') and (len(raw) == 1 or not raw.endswith(quote_mark)):
            parts = [raw[1:]]
            while at < len(lines):
                following = lines[at].rstrip()
                at += 1
                if following.endswith(quote_mark):
                    parts.append(following[:-1])
                    break
                parts.append(following)
            value = "\n".join(parts)
        else:
            value = _unquote(raw)
        if _worth_hiding(value):
            found[matched.group(1)] = value
    return found


def _credential_values(path: str, text: str) -> dict:
    """{label: value} of the secrets in a credential file that is not an env file."""
    base = os.path.basename(path)
    found = {}

    def keep(key: str, value) -> None:
        if isinstance(value, str) and _worth_hiding(value):
            found[f"{base} {key}"] = value

    if base.lower().endswith(PRIVATE_KEY_SUFFIX) or base in PRIVATE_KEYS \
            or "PRIVATE KEY-----" in text:
        if "PRIVATE KEY-----" in text:
            body = "\n".join(line for line in text.splitlines() if "-----" not in line)
            keep("private key", body.strip())
        return found
    if base.lower().endswith(".json"):
        try:
            data = json.loads(text)
        except ValueError:
            return found

        def walk(value, key=""):
            if isinstance(value, dict):
                for inner, item in value.items():
                    walk(item, str(inner))
            elif isinstance(value, list):
                for item in value:
                    walk(item, key)
            elif key and _SECRET_NAME.search(key):
                keep(key, value)
        walk(data)
        return found
    if base in (".netrc", "_netrc"):
        words = text.split()
        for at, word in enumerate(words[:-1]):
            if word in ("password", "account"):
                keep(word, words[at + 1])
        return found
    if base == ".git-credentials":
        for line in text.splitlines():
            try:
                keep("password", urlsplit(line.strip()).password)
            except ValueError:
                continue
        return found
    # .npmrc, .pypirc, ~/.aws/credentials: `key = value` lines, and only the
    # keys that say they hold a credential - a username or an access key id
    # is how the secret is looked up, not the secret.
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith(("#", ";", "[")):
            continue
        key, sign, value = line.partition("=")
        if sign and _SECRET_NAME.search(key) and not re.search(r"_ID$|USER", key.strip(), re.I):
            keep(key.strip().rsplit(":", 1)[-1], _unquote(value.strip()))
    return found


def _read(path: str, env: bool = True) -> dict:
    """One secret file as {name: value}. Cached against its size and mtime."""
    try:
        stamp = os.stat(path)
        key = (stamp.st_mtime_ns, stamp.st_size, env)
    except OSError:
        _cache.pop(path, None)
        return {}
    cached = _cache.get(path)
    if cached and cached[0] == key:
        return cached[1]
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as handle:
            text = handle.read()
        found = _env_values(text) if env else _credential_values(path, text)
    except OSError:
        found = {}
    _cache[path] = (key, found)
    return found


def _is_env_name(name: str) -> bool:
    lowered = name.lower()
    if any(word in lowered for word in NEVER):
        return False
    extra = [n for n in _cfg("SECRET_FILES") if isinstance(n, str)]
    return name in FILENAMES or name in extra or lowered.startswith(".env.")


def _is_credential_name(name: str) -> bool:
    lowered = name.lower()
    if lowered.endswith(".pub") or any(word in lowered for word in NEVER):
        return False
    return (name in CREDENTIAL_FILES or name in PRIVATE_KEYS
            or lowered.endswith(PRIVATE_KEY_SUFFIX))


_walked: dict = {}          # root -> (when, [(path, is_env)])
_watched: list = []         # secret files outside the workspace that a tool named


def _find_secret_files(root: str) -> list:
    """The secret files under `root`, nearest first, skipping dependencies and builds.

    Only the working directory and the repository root used to be looked at,
    so `apps/api/.env` in a monorepo went to the model whole.
    """
    now = time.monotonic()
    cached = _walked.get(root)
    if cached and now - cached[0] < _WALK_TTL:
        return cached[1]
    found, seen = [], 0
    for directory, folders, names in os.walk(root):
        seen += 1
        depth = directory[len(root):].count(os.sep)
        folders[:] = sorted(f for f in folders if f not in _SKIP_DIRS) \
            if depth < _WALK_DEPTH and seen < _WALK_DIRS else []
        for name in sorted(names):
            if _is_env_name(name):
                found.append((os.path.join(directory, name), True))
            elif _is_credential_name(name):
                found.append((os.path.join(directory, name), False))
    _walked[root] = (now, found)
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
    # cache: a `.env` made a moment ago was not hidden until the cache ran out.
    fresh = []
    for directory in dict.fromkeys((here, root)):
        try:
            names = sorted(os.listdir(directory))
        except OSError:
            continue
        fresh += [(os.path.join(directory, name), _is_env_name(name)) for name in names
                  if _is_env_name(name) or _is_credential_name(name)]
    found = []
    for path, is_env in (fresh + _find_secret_files(here)
                          + (_find_secret_files(root) if root != here else []) + _watched):
        if is_env == env and path not in found and os.path.isfile(path):
            found.append(path)
    if not env:
        found += [p for p in (os.path.expanduser(h) for h in HOME_FILES)
                  if os.path.isfile(p) and p not in found]
    return found


def known() -> dict:
    """Every `.env` secret this workspace declares, as {name: value}. Nearest wins."""
    if not enabled():
        return {}
    merged = {}
    for path in files():
        for name, value in _read(path).items():
            merged.setdefault(name, value)
    return merged


def credentials() -> dict:
    """Every credential-file secret, as {label: value}. Hidden, never filled in."""
    if not enabled():
        return {}
    merged = {}
    for path in files(env=False):
        for label, value in _read(path, env=False).items():
            merged.setdefault(label, value)
    return merged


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


# Names in the person's environment that hold a credential. `run_cmd` keeps
# them - `gh` needs GH_TOKEN, `aws` its keys - but its output does not: `env`
# printed every one of them into the conversation, and from there to the
# provider. The suffixes are the names that only look like one: a socket path,
# a session id, a display type.
_SECRET_NAME = re.compile(r"TOKEN|SECRET|PASSW(OR)?D|PASSPHRASE|API_?KEY|ACCESS_?KEY|"
                          r"PRIVATE_?KEY|CREDENTIAL|AUTH|COOKIE|SESSION_?KEY", re.I)
_NOT_SECRET_SUFFIX = ("_SOCK", "_PATH", "_DIR", "_FILE", "_TYPE", "_ID", "_ADDRESS",
                      "_MODE", "_CLASS", "_DESKTOP")


def environment_secrets() -> dict:
    """{"$NAME": value} for the credentials in this process's environment."""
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


def _variants(value: str) -> list:
    """The forms a value is printed in besides itself, each worth hiding.

    A value appears URL-encoded in a connection string or a curl line, JSON-
    escaped in a config dump, base64'd by `| base64`, and - over several lines -
    a line at a time. Matched only as itself, each of those went out whole.
    Not every transformation can be listed (reversed, split, hashed); what
    covers those is not running the command (`SECRET_USE`).
    """
    forms = [value]
    for text in (value, value.replace("\\n", "\n") if "\\n" in value else ""):
        if text and "\n" in text:
            forms += [line.strip() for line in text.splitlines() if "-----" not in line]
            forms.append(text.replace("\n", "\\n"))
    forms += [quote(value, safe=""), quote(value), quote_plus(value), json.dumps(value)[1:-1]]
    for raw in (value, value + "\n"):
        coded = base64.b64encode(raw.encode("utf-8", "surrogatepass")).decode("ascii")
        forms += [coded, coded.rstrip("=")]
    shortest = max(1, int(_cfg("SECRET_MIN_LENGTH")))
    return [form for form in dict.fromkeys(forms) if len(form) >= shortest]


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


_needle_cache: dict = {"key": None, "needles": []}


def _needles() -> list:
    """(text, replacement, name) for every project secret in every form, longest first."""
    env, creds = known(), credentials()
    key = (tuple(sorted(env.items())), tuple(sorted(creds.items())),
           int(_cfg("SECRET_MIN_LENGTH")))
    if _needle_cache["key"] != key:
        needles = []
        for name, value in env.items():
            needles += [(form, PLACEHOLDER % name, name) for form in _variants(value)]
            password = _url_password(value)
            if password:
                # Printed decoded by whatever connects with it. Not as the
                # placeholder: filled back in there, it would be the whole URL.
                needles += [(form, OWN % f"{name} password", name) for form in _variants(password)]
        for label, value in creds.items():
            needles += [(form, OWN % label, label) for form in _variants(value)]
        needles.sort(key=lambda needle: -len(needle[0]))
        _needle_cache.update(key=key, needles=needles)
    return _needle_cache["needles"]


def redact(text):
    """Replace every known secret in `text`, in any form it is known in.

    A `.env` value becomes the placeholder for its name; a credential file's
    becomes `[hidden: <file> <key>]`. Longest first, so a value that contains
    another - a URL holding a password - is replaced whole rather than left
    with a placeholder embedded in it.

    The harness's own keys go first and go always (`hide_own`), whatever
    `SECRET_REDACT` says: `cat ~/.aetheris/providers.json`, `env`, a grep over
    the home directory - whatever a tool printed, the key is not in it.
    """
    if not isinstance(text, str) or not text:
        return text
    text = hide_own(text)
    for needle, replacement, _ in _needles():
        if needle in text:
            text = text.replace(needle, replacement)
    return text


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
