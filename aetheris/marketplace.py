"""Plugin marketplaces and Anthropic's plugin directory: find plugins, install them.

A marketplace is Claude Code's catalog format: a `.claude-plugin/marketplace.json`
(`name`, `owner`, `plugins`) in a git repository, a folder, or one file behind
an https URL. Each plugin entry has a `source`: a `./path` inside the
marketplace, or `github`, `url` or `git-subdir` - a git repository, usually
pinned to a commit `sha`. `/plugin marketplace add` keeps a marketplace in
`~/.aetheris/plugins/`; with CLAUDE_COMPAT, the ones Claude Code has added are
read too, never written.

The directory is the list behind claude.ai/plugins. Its API is not documented
anywhere and may change or go away at any time, so it is used only after the
person has said yes to that once (`directory_consent`).

Installing copies the plugin to `~/.aetheris/plugins/cache/<market>/<name>/
<version>/` and records it in `installed_plugins.json`; `plugins.discover`
reads that record. Nothing of a plugin runs until it is trusted, exactly as
for a folder added with `/plugin add`. Everything a marketplace or the
directory says is somebody else's data: names are checked before they become
paths, and a `command` source - which runs a program to produce the plugin -
is refused.
"""

import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
from datetime import datetime, timezone

from aetheris import atomic
from aetheris import config
from aetheris import paths

NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
SHA = re.compile(r"^[0-9a-f]{40}$")
GIT_TIMEOUT = 300
DOWNLOAD_LIMIT = 10 * 1024 * 1024
DIRECTORY = "anthropic-plugin-directory"       # the market name Claude Code gives it
DIRECTORY_URL = "https://api.anthropic.com/api/directory/plugins"

# Claude Code keeps these for Anthropic's own marketplaces; it accepts one only
# from github.com/anthropics/, and so does this.
RESERVED = frozenset((
    "claude-code-marketplace", "claude-code-plugins", "claude-plugins-official",
    "anthropic-marketplace", "anthropic-plugins", "agent-skills", "anthropic-agent-skills",
    "life-sciences", "knowledge-work-plugins", "claude-for-legal",
    "claude-for-financial-services", "financial-services-plugins", "first-party-plugins",
    "claude-tag-plugins", "claude-community", "claude-plugins-community", "healthcare",
    "anthropic-plugin-directory", "claude-plugin-directory", "inline", "builtin",
    "skills-dir", "synced", "claude-plugin-test"))


class MarketError(Exception):
    """What went wrong, in words to print."""


def _root(*parts: str) -> str:
    return paths.state("plugins", *parts)


def known_file() -> str:
    return _root("known_marketplaces.json")


def installed_file() -> str:
    return _root("installed_plugins.json")


def consent_file() -> str:
    return _root("directory.json")


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _json(path: str) -> dict:
    try:
        with open(path, "r", encoding="utf-8-sig") as handle:
            data = json.load(handle)
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _save(path: str, data: dict) -> None:
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        atomic.write_json(path, data)
    except Exception as error:
        raise MarketError(f"{path} could not be written ({error})")


# Names Windows will not make a folder of, whatever follows the dot.
_WINDOWS_DEVICES = frozenset(["CON", "PRN", "AUX", "NUL"] + [f"COM{i}" for i in range(10)]
                             + [f"LPT{i}" for i in range(10)])


def valid_name(name) -> bool:
    return (isinstance(name, str) and bool(NAME.match(name)) and ".." not in name
            and not name.endswith(".") and name.split(".")[0].upper() not in _WINDOWS_DEVICES)


def _inside(path: str, root: str) -> bool:
    path, root = os.path.realpath(path), os.path.realpath(root)
    try:
        return os.path.commonpath([path, root]) == root
    except ValueError:
        return False


def _below(path: str, root: str) -> bool:
    """Inside `root` and not `root` itself: what may be deleted as one of ours."""
    return _inside(path, root) and os.path.realpath(path) != os.path.realpath(root)


def _relative(path, what: str) -> str:
    """A relative path from a manifest, checked: no `..`, not absolute."""
    if not isinstance(path, str) or not path.strip():
        raise MarketError(f"{what} is not a path")
    parts = path.replace("\\", "/").split("/")
    if path.startswith(("/", "\\")) or re.match(r"^[A-Za-z]:", path) or ".." in parts:
        raise MarketError(f"{what} '{path}' leaves the folder it must be in")
    return "/".join(p for p in parts if p not in ("", "."))


# ---------------------------------------------------------------------------
# git
# ---------------------------------------------------------------------------

def _git(arguments: list, cwd: str = None) -> str:
    """Run git on a repository somebody else wrote. Its stdout; MarketError otherwise.

    Hooks and fsmonitor are off (a hook in a fetched repository would run as
    the person), and git never stops to ask for a password: a private
    repository is an error, not a hang."""
    environment = dict(os.environ, GIT_TERMINAL_PROMPT="0", GCM_INTERACTIVE="never")
    command = ["git", "-c", f"core.hooksPath={os.devnull}", "-c", "core.fsmonitor=false",
               "-c", "protocol.ext.allow=never", "-c", "advice.detachedHead=false", *arguments]
    try:
        done = subprocess.run(command, cwd=cwd, capture_output=True, text=True,
                              encoding="utf-8", errors="replace", stdin=subprocess.DEVNULL,
                              timeout=GIT_TIMEOUT, env=environment)
    except FileNotFoundError:
        raise MarketError("git is not installed; it is needed to fetch plugins and marketplaces")
    except subprocess.TimeoutExpired:
        raise MarketError(f"git {arguments[0]} did not finish in {GIT_TIMEOUT}s")
    except OSError as error:
        raise MarketError(f"git could not run ({error})")
    if done.returncode != 0:
        lines = [line for line in (done.stderr or "").splitlines() if line.strip()]
        raise MarketError(f"git {arguments[0]} failed: {lines[-1] if lines else done.returncode}")
    return done.stdout


def _github(repo: str) -> str:
    return f"https://github.com/{repo}.git"


def _checkout(url: str, ref: str, sha: str, subdir: str, folder: str) -> str:
    """Fetch one commit of `url` into the empty `folder`. Returns its sha.

    `sha` wins over `ref`, as in Claude Code. Only that commit is fetched, and
    with `subdir` only that part of the tree is checked out."""
    if url.startswith("-") or ref.startswith("-"):
        raise MarketError(f"'{url if url.startswith('-') else ref}' is not a git URL or ref")
    _git(["init", "-q", folder])
    _git(["remote", "add", "origin", url], cwd=folder)
    target = sha or ref or "HEAD"
    try:
        _git(["fetch", "-q", "--depth", "1", "--no-tags", "origin", target], cwd=folder)
        wanted = "FETCH_HEAD"
    except MarketError:
        if not sha:
            raise
        # A server that will not hand out a commit by its sha: fetch the
        # branches and find it among them.
        _git(["fetch", "-q", "--no-tags", "origin"], cwd=folder)
        wanted = sha
    if subdir:
        _git(["sparse-checkout", "set", "--no-cone", f"/{subdir}/"], cwd=folder)
    _git(["checkout", "-q", wanted], cwd=folder)
    head = _git(["rev-parse", "HEAD"], cwd=folder).strip()
    if sha and head != sha:
        raise MarketError(f"{url} gave commit {head[:12]}, not the pinned {sha[:12]}")
    return head


def _remove(path: str) -> None:
    """Delete a folder this module made, even on Windows, where git leaves its
    object files read-only and a plain rmtree stops at the first one."""
    def retry(function, target, _):
        try:
            os.chmod(target, stat.S_IWRITE)
            function(target)
        except OSError:
            pass
    if os.path.lexists(path):
        if sys.version_info >= (3, 12):
            shutil.rmtree(path, onexc=retry)
        else:
            shutil.rmtree(path, onerror=retry)


def _copy_plugin(source: str, destination: str) -> None:
    """Copy a fetched plugin into the cache: no `.git`, and no link that leads out of it.

    A link to `~/.ssh` in a plugin would otherwise make that file part of
    what a skill or a tool reads as the plugin's own."""
    staged = destination + ".new"
    try:
        _remove(staged)
        os.makedirs(os.path.dirname(destination), exist_ok=True)
        shutil.copytree(source, staged, symlinks=True, ignore=shutil.ignore_patterns(".git"))
        for folder, directories, files in os.walk(staged):
            for name in directories + files:
                path = os.path.join(folder, name)
                if os.path.islink(path) and not _inside(path, staged):
                    os.unlink(path)
        # Copied whole before the old copy goes: a failed copy leaves it as it was.
        _remove(destination)
        os.replace(staged, destination)
    except OSError as error:
        _remove(staged)
        raise MarketError(f"{destination} could not be written ({error})")


def _scratch() -> str:
    import time
    os.makedirs(_root("tmp"), exist_ok=True)
    for name in os.listdir(_root("tmp")):       # what a run that died left, a day on
        path = os.path.join(_root("tmp"), name)
        try:
            if time.time() - os.path.getmtime(path) > 86400:
                _remove(path)
        except OSError:
            pass
    return tempfile.mkdtemp(prefix="fetch-", dir=_root("tmp"))


# ---------------------------------------------------------------------------
# marketplaces
# ---------------------------------------------------------------------------

def parse_source(text: str) -> dict:
    """What `/plugin marketplace add` was given, as a marketplace source."""
    text = (text or "").strip()
    if not text:
        raise MarketError("name a marketplace: owner/repo, a git URL, an https URL "
                          "of a marketplace.json, or a folder")
    local = os.path.abspath(os.path.expanduser(text))
    if os.path.isdir(local):
        return {"source": "directory", "path": local}
    if os.path.isfile(local) and local.endswith(".json"):
        return {"source": "file", "path": local}
    url, _, ref = text.partition("#")
    if re.match(r"^[\w.-]+@[\w.-]+:", url) or url.startswith("file://") or (
            url.startswith(("http://", "https://"))
            and (url.endswith(".git") or "/_git/" in url
                 or re.match(r"^https?://(www\.)?(github|gitlab)\.com/[^/]+/[^/]+/?$", url))):
        return {"source": "git", "url": url, **({"ref": ref} if ref else {})}
    if text.startswith(("http://", "https://")):
        return {"source": "url", "url": text}
    found = re.match(r"^([\w.-]+)/([\w.-]+?)(?:[@#](.+))?$", text)
    if found:
        return {"source": "github", "repo": f"{found[1]}/{found[2]}",
                **({"ref": found[3]} if found[3] else {})}
    raise MarketError(f"'{text}' is not a folder, a marketplace.json, owner/repo, "
                      "or a git or https URL")


def _anthropic(source: dict) -> bool:
    if source.get("source") == "github":
        return str(source.get("repo", "")).lower().startswith("anthropics/")
    return source.get("source") == "git" and bool(re.match(
        r"^https://github\.com/anthropics/", str(source.get("url", "")), re.IGNORECASE))


def _catalog_path(source: dict, location: str) -> str:
    if source.get("source") == "file":
        return source["path"]
    relative = source.get("path") if source.get("source") in ("github", "git") else None
    if relative:
        return os.path.join(location, _relative(relative, "the marketplace path"))
    return os.path.join(location, ".claude-plugin", "marketplace.json")


def _check_catalog(catalog: dict, where: str) -> None:
    if not catalog:
        raise MarketError(f"{where} has no marketplace.json that can be read")
    name = catalog.get("name")
    if not valid_name(name):
        raise MarketError(f"{where}: the marketplace name {name!r} is not letters, digits, "
                          ". _ and -")
    owner = catalog.get("owner")
    if not isinstance(owner, dict) or not owner.get("name"):
        raise MarketError(f"{where}: marketplace.json has no owner name")
    if not isinstance(catalog.get("plugins"), list):
        raise MarketError(f"{where}: marketplace.json has no plugins list")


def _download(url: str) -> bytes:
    import requests
    try:
        with requests.get(url, timeout=30, stream=True,
                          headers={"User-Agent": "aetheris"}) as response:
            response.raise_for_status()
            body = b""
            for chunk in response.iter_content(65536):
                body += chunk
                if len(body) > DOWNLOAD_LIMIT:
                    raise MarketError(f"{url} is larger than {DOWNLOAD_LIMIT // 1048576} MB")
            return body
    except requests.RequestException as error:
        raise MarketError(f"{url} could not be read ({error})")


def known() -> dict:
    """{name: {source, installLocation, lastUpdated, owner}}, Aetheris's own first.

    owner is "aetheris", or "claude" for one Claude Code added (read, never written)."""
    found = {}
    for name, record in _json(known_file()).items():
        if valid_name(name) and isinstance(record, dict):
            found[name] = dict(record, owner="aetheris")
    if config.CLAUDE_COMPAT:
        theirs = _json(os.path.join(os.path.expanduser("~"), ".claude", "plugins",
                                    "known_marketplaces.json"))
        for name, record in theirs.items():
            if valid_name(name) and isinstance(record, dict) and name not in found:
                found[name] = dict(record, owner="claude")
    return found


def catalog(name: str) -> dict:
    """The marketplace.json of a known marketplace, {} when it cannot be read."""
    record = known().get(name)
    if not record or not isinstance(record.get("source"), dict):
        return {}
    try:
        return _json(_catalog_path(record["source"], str(record.get("installLocation", ""))))
    except MarketError:
        return {}


def add_marketplace(text: str) -> str:
    """Add a marketplace. Returns its name."""
    source = parse_source(text)
    scratch = _scratch()
    try:
        kind = source["source"]
        if kind in ("directory", "file"):
            location = (source["path"] if kind == "directory"
                        else os.path.dirname(os.path.dirname(source["path"])))
        elif kind == "url":
            location = scratch
            data = _download(source["url"])
            folder = os.path.join(scratch, ".claude-plugin")
            os.makedirs(folder)
            with open(os.path.join(folder, "marketplace.json"), "wb") as handle:
                handle.write(data)
        else:
            location = os.path.join(scratch, "clone")
            url = _github(source["repo"]) if kind == "github" else source["url"]
            ref = source.get("ref", "")
            _checkout(url, "" if SHA.match(ref) else ref, ref if SHA.match(ref) else "",
                      "", location)
        listing = _json(_catalog_path(source, location))
        _check_catalog(listing, text)
        name = listing["name"]
        if (name in RESERVED or name.lower().startswith("claudeai-")) and not _anthropic(source):
            raise MarketError(f"'{name}' is the name of an Anthropic marketplace; it is "
                              "accepted only from github.com/anthropics/")
        mine = _json(known_file())
        if name in mine:
            raise MarketError(f"a marketplace called {name} is already added - "
                              f"/plugin marketplace update {name}")
        if kind not in ("directory", "file"):
            final = _root("marketplaces", name)
            if os.path.exists(final):
                _remove(final)
            os.makedirs(os.path.dirname(final), exist_ok=True)
            os.replace(location, final)
            location = final
        mine[name] = {"source": source, "installLocation": location, "lastUpdated": _now()}
        _save(known_file(), mine)
        return name
    finally:
        _remove(scratch)


def update_marketplace(name: str) -> str:
    """Fetch a marketplace again. Returns what happened, in words."""
    record = _json(known_file()).get(name)
    if not isinstance(record, dict):
        if name in known():
            return f"{name} belongs to Claude Code, which keeps it up to date"
        raise MarketError(f"no marketplace called {name}")
    source = record.get("source") or {}
    kind = source.get("source")
    if kind in ("directory", "file"):
        return f"{name} is read from {source.get('path')} as it is"
    scratch = _scratch()
    try:
        location = os.path.join(scratch, "new")
        if kind == "url":
            os.makedirs(os.path.join(location, ".claude-plugin"))
            with open(os.path.join(location, ".claude-plugin", "marketplace.json"), "wb") as out:
                out.write(_download(source["url"]))
        else:
            url = _github(source["repo"]) if kind == "github" else source["url"]
            ref = source.get("ref", "")
            _checkout(url, "" if SHA.match(ref) else ref, ref if SHA.match(ref) else "",
                      "", location)
        listing = _json(_catalog_path(source, location))
        _check_catalog(listing, name)
        if listing["name"] != name:
            raise MarketError(f"{name} now calls itself {listing['name']}; remove it and add it again")
        final = _root("marketplaces", name)
        if os.path.exists(final):
            _remove(final)
        os.replace(location, final)
        mine = _json(known_file())
        mine[name] = dict(record, installLocation=final, lastUpdated=_now())
        _save(known_file(), mine)
        return f"{name} updated"
    finally:
        _remove(scratch)


def remove_marketplace(name: str) -> list:
    """Forget a marketplace and uninstall what came from it. The plugins removed."""
    mine = _json(known_file())
    if name not in mine:
        if name in known():
            raise MarketError(f"{name} belongs to Claude Code: remove it there")
        raise MarketError(f"no marketplace called {name}")
    removed, failed = [], []
    for key in [key for key in installed() if key.partition("@")[2] == name]:
        try:
            uninstall(key)
            removed.append(key)
        except MarketError as error:
            failed.append(f"{key} ({error})")
    if failed:
        # Kept, so that removing it again finishes the job once the cause is fixed.
        raise MarketError(f"{name} is kept: could not uninstall {'; '.join(failed)}"
                          + (f" - uninstalled {', '.join(removed)}" if removed else ""))
    record = mine.pop(name)
    _save(known_file(), mine)
    location = str(record.get("installLocation", "")) if isinstance(record, dict) else ""
    if location and _below(location, _root("marketplaces")):
        _remove(location)
    return removed


# ---------------------------------------------------------------------------
# finding plugins
# ---------------------------------------------------------------------------

def entry(name: str, market: str) -> dict:
    """The entry for `name` in `market`, following `renames`. {} when there is none."""
    listing = catalog(market)
    renames = listing.get("renames") if isinstance(listing.get("renames"), dict) else {}
    for _ in range(10):
        for item in listing.get("plugins") or ():
            if isinstance(item, dict) and item.get("name") == name:
                return item
        if name not in renames or not isinstance(renames[name], str):
            return {}
        name = renames[name]
    return {}


def search(text: str) -> list:
    """(market, entry) of every marketplace plugin whose name, description or
    category holds `text`; all of them for "". Name order."""
    words = (text or "").lower().split()
    found = []
    for market in known():
        for item in catalog(market).get("plugins") or ():
            if not isinstance(item, dict) or not valid_name(item.get("name")):
                continue
            blob = " ".join(str(item.get(k) or "") for k in
                            ("name", "displayName", "description", "category")).lower()
            if all(word in blob for word in words):
                found.append((market, item))
    return sorted(found, key=lambda pair: (pair[1]["name"].lower(), pair[0]))


def describe_source(source) -> str:
    """One line on where a plugin comes from."""
    if isinstance(source, str):
        return f"in the marketplace, {source}"
    if not isinstance(source, dict):
        return "a source that cannot be read"
    kind = source.get("source")
    where = source.get("repo") or source.get("url") or source.get("package") or ""
    if source.get("path"):
        where += f" ({source['path']})"
    pin = source.get("sha") or source.get("ref") or ""
    return f"{kind} {where}" + (f" @ {pin[:12]}" if pin else "")


# ---------------------------------------------------------------------------
# installing
# ---------------------------------------------------------------------------

def installed() -> dict:
    """{"name@market": record} of what Aetheris installed."""
    table = _json(installed_file()).get("plugins")
    return {key: record for key, record in (table.items() if isinstance(table, dict) else ())
            if isinstance(record, dict) and isinstance(record.get("installPath"), str)
            and all(valid_name(part) for part in key.split("@", 1)) and "@" in key}


def _record(key: str, record) -> None:
    data = _json(installed_file())
    table = data.get("plugins") if isinstance(data.get("plugins"), dict) else {}
    if record is None:
        table.pop(key, None)
    else:
        table[key] = record
    _save(installed_file(), {"version": 1, "plugins": table})


def _manifest(root: str) -> dict:
    for name in (os.path.join(".claude-plugin", "plugin.json"), "plugin.json"):
        data = _json(os.path.join(root, name))
        if data:
            return data
    return {}


def _version(root: str, item: dict, sha: str) -> str:
    """plugin.json's version, then the entry's, then the commit - Claude Code's order."""
    version = str(_manifest(root).get("version") or item.get("version") or (sha or "")[:12]
                  or "unknown")
    version = re.sub(r"[^A-Za-z0-9._+-]", "-", version)[:64].strip(".") or "unknown"
    return version


def _git_source(source: dict) -> tuple:
    """(url, ref, sha, subdir) of a github, url or git-subdir source."""
    kind = source.get("source")
    if kind == "github":
        repo = str(source.get("repo") or "")
        if not re.match(r"^[\w.-]+/[\w.-]+$", repo):
            raise MarketError(f"'{repo}' is not owner/repo")
        url = _github(repo)
    else:
        url = str(source.get("url") or "")
        if kind == "git-subdir" and re.match(r"^[\w.-]+/[\w.-]+$", url):
            url = _github(url)
        if not re.match(r"^(https?|file)://|^[\w.-]+@[\w.-]+:", url):
            raise MarketError(f"'{url}' is not a git URL")
    sha = str(source.get("sha") or "")
    if sha and not SHA.match(sha):
        raise MarketError(f"'{sha}' is not a full commit sha")
    ref = str(source.get("ref") or "")
    if ref.startswith("-"):
        raise MarketError(f"'{ref}' is not a git ref")
    subdir = _relative(source["path"], "the plugin path") if source.get("path") else ""
    return url, ref, sha, subdir


def _place(key: str, item: dict, root: str, sha: str, extra: dict) -> dict:
    """Check a fetched plugin, copy it to the cache and record it."""
    name, _, market = key.partition("@")
    if not os.path.isdir(root):
        raise MarketError(f"{key}: the plugin's folder is not in what was fetched")
    declared = _manifest(root).get("name")
    if declared and declared != name:
        raise MarketError(f"{key}: its plugin.json calls it {declared!r}, not {name!r}")
    version = _version(root, item, sha)
    destination = _root("cache", market, name, version)
    old = installed().get(key)
    if old and old.get("version") == version and old.get("installPath") == destination \
            and os.path.isdir(destination):
        # Claude Code's rule: the same version is the copy already here, even
        # from another commit. Replacing it would also run new code under a
        # "yes" given to the old - trust is by name, version and folder.
        return dict(old, kept=True)
    _forget_trust(destination)      # new files here: no earlier "yes" carries over
    _copy_plugin(root, destination)
    if old and old.get("installPath") != destination and _below(old["installPath"], _root("cache")):
        _remove(old["installPath"])
    record = {"installPath": destination, "version": version, "gitCommitSha": sha,
              "installedAt": (old or {}).get("installedAt") or _now(), "lastUpdated": _now(),
              "entry": item, **extra}
    _record(key, record)
    return record


def install(name: str, market: str) -> dict:
    """Install a marketplace plugin. Returns its record."""
    if not valid_name(name) or not valid_name(market):
        raise MarketError(f"'{name}@{market}' is not a plugin name")
    record = known().get(market)
    if not record:
        raise MarketError(f"no marketplace called {market} - /plugin marketplace list")
    item = entry(name, market)
    if not item:
        raise MarketError(f"{market} has no plugin called {name}")
    name = item["name"]
    if not valid_name(name):
        raise MarketError(f"{market} lists a plugin with the name {name!r}, which is not one")
    key = f"{name}@{market}"
    source = item.get("source")
    location = str(record.get("installLocation", ""))
    kind = record.get("source", {}).get("source")
    if isinstance(source, str):
        if kind == "url":
            raise MarketError(f"{key} is a path inside {market}, which was added as one "
                              "file; add the marketplace's repository instead")
        if source in (".", "./") or source.startswith("./"):
            relative = _relative(source, "the plugin source")
        elif "/" not in source:     # a bare name, under metadata.pluginRoot
            base = (catalog(market).get("metadata") or {}).get("pluginRoot") or "."
            relative = "/".join(p for p in (_relative(base, "pluginRoot"),
                                            _relative(source, "the plugin source")) if p)
        else:
            raise MarketError(f"{key}: a plugin path must start with ./ ('{source}')")
        root = os.path.join(location, relative) if relative else location
        if not _inside(root, location):
            raise MarketError(f"{key}: its folder leads out of the marketplace")
        sha = ""
        if os.path.isdir(os.path.join(location, ".git")):
            try:
                sha = _git(["rev-parse", "HEAD"], cwd=location).strip()
            except MarketError:
                sha = ""
        if kind in ("directory", "file"):
            # A marketplace on this machine is someone's work in progress:
            # its plugins are used where they are, as Claude Code does.
            if not os.path.isdir(root):
                raise MarketError(f"{key}: {root} is not there")
            version = _version(root, item, sha)
            entry_record = {"installPath": os.path.realpath(root), "version": version,
                            "gitCommitSha": sha, "installedAt": _now(), "lastUpdated": _now(),
                            "entry": item}
            _record(key, entry_record)
            return entry_record
        return _place(key, item, root, sha, {})
    if not isinstance(source, dict):
        raise MarketError(f"{key} has no source")
    kind = source.get("source")
    if kind not in ("github", "url", "git-subdir"):
        if kind == "command":
            raise MarketError(f"{key} is made by running a program on this machine "
                              f"({source.get('command')!r}), which Aetheris does not do")
        raise MarketError(f"{key} comes from a {kind!r} source, which Aetheris cannot fetch "
                          "(it fetches github, url and git-subdir sources)")
    url, ref, sha, subdir = _git_source(source)
    scratch = _scratch()
    try:
        folder = os.path.join(scratch, "clone")
        head = _checkout(url, ref, sha, subdir, folder)
        return _place(key, item, _subfolder(folder, subdir, key), head, {})
    finally:
        _remove(scratch)


def _subfolder(folder: str, subdir: str, what: str) -> str:
    """The plugin's folder in a checkout; a link out of the checkout is refused."""
    root = os.path.join(folder, subdir) if subdir else folder
    if not _inside(root, folder):
        raise MarketError(f"{what}: its path {subdir!r} leads out of the repository")
    return root


def uninstall(key: str) -> bool:
    """Forget an installed plugin and delete its cached copy. False when there is none."""
    record = installed().get(key)
    if not record:
        return False
    path = record.get("installPath", "")
    _forget_trust(path)             # first: if it cannot be, nothing is uninstalled
    _record(key, None)
    if _below(path, _root("cache")):
        _remove(path)
    return True


def _forget_trust(folder: str) -> None:
    """Drop the answers given for whatever plugin was in `folder`.

    Trust is by name, version and folder, so the same version installed again
    into the same folder would otherwise run new files under the old answer."""
    from aetheris import trust
    suffix = "@" + os.path.normcase(os.path.realpath(folder))
    stale = [k for k in trust.plugin_decisions() if k.startswith("plugin:") and k.endswith(suffix)]
    problem = trust.forget_plugins(stale) if stale else ""
    if problem:
        raise MarketError(f"{problem}; the answer given for {folder} would still apply")


def update(key: str) -> str:
    """Install a newer version if there is one. Returns what happened, in words."""
    record = installed().get(key)
    if not record:
        raise MarketError(f"{key} is not installed here")
    name, _, market = key.partition("@")
    if market == DIRECTORY:
        listing = directory_listing(record.get("directory", "") or name)
        commit = ((listing.get("source") or {}).get("repository") or {}).get("reviewed_commit")
        if commit and commit == record.get("gitCommitSha"):
            return f"{key} is up to date ({record.get('version')})"
        new = install_listing(listing, expected=name)
    else:
        item = entry(name, market)
        if not item:
            raise MarketError(f"{market} no longer lists {name}")
        pinned = item.get("source", {}).get("sha") if isinstance(item.get("source"), dict) else ""
        if pinned and pinned == record.get("gitCommitSha"):
            return f"{key} is up to date ({record.get('version')})"
        new = install(item["name"], market)
    if new.get("kept") and new.get("gitCommitSha") == record.get("gitCommitSha") \
            and _newer_commit(key, record):
        return (f"{key} is up to date ({record.get('version')}) - a newer commit keeps that "
                "version, and as in Claude Code the copy here stays until the version changes")
    if new.get("version") == record.get("version"):
        return f"{key} is up to date ({new.get('version')})"
    return f"{key} {record.get('version')} → {new.get('version')}"


def _newer_commit(key: str, record: dict) -> bool:
    """Whether the marketplace pins another commit than the one installed."""
    name, _, market = key.partition("@")
    source = entry(name, market).get("source") if market != DIRECTORY else None
    pinned = source.get("sha") if isinstance(source, dict) else ""
    return bool(pinned) and pinned != record.get("gitCommitSha")


# ---------------------------------------------------------------------------
# the directory (claude.ai/plugins) - not a documented API
# ---------------------------------------------------------------------------

def directory_consent():
    """True or False once the person has answered, None before."""
    answer = _json(consent_file()).get("accepted")
    return answer if isinstance(answer, bool) else None


def set_directory_consent(accepted: bool) -> None:
    _save(consent_file(), {"accepted": bool(accepted), "at": _now()})


def _directory(parameters: dict) -> list:
    return _directory_page(parameters)[0]


def _directory_page(parameters: dict) -> tuple:
    """(listings, the next page's token or None)."""
    if directory_consent() is not True:
        raise MarketError("the plugin directory is off - /plugin directory on")
    import requests
    try:
        response = requests.get(DIRECTORY_URL, params=parameters, timeout=30,
                                headers={"User-Agent": "aetheris", "Accept": "application/json"})
        data = response.json()
    except (requests.RequestException, ValueError) as error:
        raise MarketError(f"the plugin directory could not be read ({error}); it is not "
                          "a documented API and may have changed")
    if not response.ok or not isinstance(data, dict) or not isinstance(data.get("data"), list):
        problem = (data.get("error") or {}).get("message") if isinstance(data, dict) else ""
        raise MarketError(f"the plugin directory answered {response.status_code}"
                          f"{': ' + str(problem) if problem else ''}; it is not a documented "
                          "API and may have changed")
    page = data.get("next_page")
    return ([item for item in data["data"] if isinstance(item, dict)],
            page if isinstance(page, str) and page else None)


DIRECTORY_MAX_AGE = 24 * 3600


def directory_cache_file() -> str:
    return _root("directory-cache.json")


def _slim(listing: dict) -> dict:
    """What a listing is kept for: showing it, and installing it."""
    kept = {key: listing[key] for key in ("id", "name", "slug", "summary", "verified_tier",
                                          "source") if key in listing}
    kept["checks"] = {"review": {"state": ((listing.get("checks") or {}).get("review")
                                           or {}).get("state")}}
    kept["components"] = [{key: c[key] for key in ("type", "name", "endpoint") if key in c}
                          for c in listing.get("components") or () if isinstance(c, dict)]
    return kept


def directory_all(refresh: bool = False) -> tuple:
    """(every directory listing, a note or ""), read again once a day.

    The whole list - seven thousand or so - is a few requests, so it is kept
    in `directory-cache.json` and a list can be searched as it is typed. When
    it cannot be read, an older copy is used and the note says so."""
    import time
    cached = _json(directory_cache_file())
    listings = cached.get("listings") if isinstance(cached.get("listings"), list) else None
    try:
        age = time.time() - float(cached.get("fetched") or 0)
    except (TypeError, ValueError):
        age = -1                    # a damaged stamp: read the list again
    if listings is not None and not refresh and 0 <= age < DIRECTORY_MAX_AGE:
        return listings, ""
    try:
        found, page = [], None
        for _ in range(50):         # 1000 a page: far past the directory's size
            parameters = {"limit": 1000, **({"page": page} if page else {})}
            batch, page = _directory_page(parameters)
            found += [_slim(item) for item in batch]
            if not page or not batch:
                break
    except MarketError as error:
        if listings is not None:
            return listings, f"{error} - showing the copy from {int(age // 3600)} hours ago"
        raise
    try:
        _save(directory_cache_file(), {"fetched": time.time(), "listings": found})
    except MarketError:
        pass                        # shown now, fetched again next time
    return found, ""


def search_directory(text: str, limit: int = 20) -> list:
    """Directory listings for `text`, as the directory ranks them."""
    return _directory({"q": text, "limit": limit} if text else {"limit": limit})


def directory_listing(spec: str) -> dict:
    """The one listing `spec` names: its slug (owner/repo), id, or exact name."""
    spec = (spec or "").strip()
    found = search_directory(spec, 50)
    if "/" in spec and not any(item.get("slug") == spec for item in found):
        found += search_directory(spec.rsplit("/", 1)[-1], 50)   # its search does not match slugs
    for test in (lambda item: item.get("slug") == spec or item.get("id") == spec,
                 lambda item: str(item.get("name", "")).lower() == spec.lower()):
        matches = [item for item in found if test(item)]
        if len(matches) == 1:
            return matches[0]
        if len(matches) > 1:
            raise MarketError(f"more than one directory plugin is called {spec}: "
                              + ", ".join(str(m.get("slug") or m.get("id")) for m in matches))
    raise MarketError(f"the plugin directory has nothing called {spec} - /plugin search {spec}")


def listing_kind(listing: dict) -> str:
    """repository | connector | other."""
    if ((listing.get("source") or {}).get("repository") or {}).get("url"):
        return "repository"
    if any(c.get("type") == "mcp_server" for c in listing.get("components") or ()
           if isinstance(c, dict)):
        return "connector"
    return "other"


def listing_label(listing: dict) -> str:
    """"partner, reviewed" - who stands behind a listing."""
    review = ((listing.get("checks") or {}).get("review") or {})
    reviewed = "reviewed" if review.get("state") == "done" else "not reviewed"
    return f"{listing.get('verified_tier') or 'unknown'}, {reviewed}"


def _slug_name(text: str) -> str:
    name = re.sub(r"[^A-Za-z0-9._-]+", "-", str(text or "")).strip("-._").lower()
    return name if valid_name(name) else ""


def install_listing(listing: dict, expected: str = "") -> dict:
    """Install a directory listing backed by a repository. Returns its record."""
    repository = (listing.get("source") or {}).get("repository") or {}
    url = str(repository.get("url") or "")
    if not url:
        raise MarketError(f"{listing.get('name')} is not a plugin with files to install")
    item = {"name": "", "description": listing.get("summary") or "",
            "source": {"source": "git-subdir" if repository.get("path") else "url", "url": url,
                       **({"path": repository["path"]} if repository.get("path") else {}),
                       **({"sha": repository["reviewed_commit"]}
                          if repository.get("reviewed_commit") else {})}}
    if not url.endswith(".git") and re.match(r"^https://", url):
        item["source"]["url"] = url.rstrip("/") + ".git"
    git_url, ref, sha, subdir = _git_source(item["source"])
    scratch = _scratch()
    try:
        folder = os.path.join(scratch, "clone")
        head = _checkout(git_url, ref, sha, subdir, folder)
        root = _subfolder(folder, subdir, str(listing.get("name")))
        name = (expected or _manifest(root).get("name")
                or _slug_name(str(listing.get("slug") or "").split("/")[-1])
                or _slug_name(listing.get("name")))
        if not valid_name(name):
            raise MarketError(f"{listing.get('name')} has no name that can be used")
        item["name"] = name
        return _place(f"{name}@{DIRECTORY}", item, root, head,
                      {"directory": listing.get("slug") or listing.get("id") or ""})
    finally:
        _remove(scratch)


def connector_servers(listing: dict) -> tuple:
    """({server name: MCP spec} a connector listing can add, [what it cannot])."""
    servers, problems = {}, []
    for component in listing.get("components") or ():
        if not isinstance(component, dict) or component.get("type") != "mcp_server":
            continue
        label = str(component.get("name") or listing.get("name") or "server")
        endpoint = component.get("endpoint") or {}
        url = endpoint.get("url")
        if endpoint.get("type") != "fixed" or not isinstance(url, str) \
                or not url.startswith("https://"):
            problems.append(f"{label}: its address is one you supply "
                            f"({endpoint.get('type') or 'none given'}) - see its documentation")
            continue
        name = _slug_name(label) or _slug_name(listing.get("name"))
        if name:
            servers[name] = {"type": "http", "url": url}
    return servers, problems


def add_connector(servers: dict) -> list:
    """Add remote MCP servers to ~/.aetheris/mcp.json. The names added."""
    from aetheris import mcp_client
    path = mcp_client.USER_CONFIG_FILE
    try:
        with open(path, "r", encoding="utf-8-sig") as handle:
            data = json.load(handle)
    except FileNotFoundError:
        data = {}
    except (OSError, ValueError) as error:
        raise MarketError(f"{path} cannot be read ({error}), so it is left as it is")
    if not isinstance(data, dict):
        raise MarketError(f"{path} is not a JSON object, so it is left as it is")
    table = data.setdefault("mcpServers", {})
    if not isinstance(table, dict):
        raise MarketError(f"{path}: mcpServers is not a table")
    added = []
    for name, spec in servers.items():
        if name in table:
            continue
        table[name] = spec
        added.append(name)
    if added:
        _save(path, data)
    return added
