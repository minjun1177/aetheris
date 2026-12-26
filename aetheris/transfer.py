"""Moving a chosen part of the Aetheris home to another machine.

`/export` writes the parts a person checks into one zip; `/import` reads the
parts they check back out of one, into this machine's home. Nothing is taken
whole: settings, models, MCP servers, permissions, memory, skills, sessions -
each is a row in the list, and only the checked rows travel.

Two parts are secrets: the API keys and the MCP login tokens. They go into the
zip in plain text - there is no cipher in the standard library to protect
them with - so choosing either is warned about, and confirmed a second time,
before anything is written, and the file is owner-only from the moment it is
created.

What is never offered is what belongs to this machine: checkpoints and
worktrees, the list of trusted project configs (paths here), the sandbox's and
the channel's own state, and when the update check last ran.

API keys are read from wherever they are kept - the keyring or
`providers.json` - and on import saved through `providers.save_state`, so on
the new machine they go to its keyring where it has one.
"""
import json
import os
from collections import namedtuple

from aetheris import __version__, paths

Part = namedtuple("Part", "key label paths secret")

PARTS = [
    Part("settings", "Settings", ("settings.json", "sidebar.json"), False),
    Part("providers", "Providers and models (without keys)", ("providers.json",), False),
    Part("api_keys", "API keys", (), True),
    Part("mcp", "MCP servers", ("mcp.json",), False),
    Part("mcp_tokens", "MCP login tokens", ("mcp-oauth.json",), True),
    Part("permissions", "Permissions", ("permissions.json",), False),
    Part("hooks", "Hooks", ("hooks.json",), False),
    Part("memory", "Memory and notes", ("memory.json", "notes"), False),
    Part("skills", "Skills", ("skills",), False),
    Part("commands", "Custom commands", ("commands",), False),
    Part("plugins", "Plugins", ("plugins.json",), False),
    Part("sessions", "Sessions", ("sessions",), False),
    Part("history", "Input history", ("history",), False),
]
BY_KEY = {part.key: part for part in PARTS}
KEYS_FILE = "api-keys.json"
# Parts whose contents run programs here, or decide where a key is sent: hooks,
# MCP servers, skills, commands and plugins start things; a provider's address
# is where its key goes; settings (AUTO_ALLOW) and permission rules let calls
# run unasked. Restoring one from somebody else's archive is handing them this
# machine, so it is said first.
RUNS_CODE = ("settings", "providers", "mcp", "permissions", "hooks", "skills", "commands",
             "plugins")
MAX_RESTORE_BYTES = 4 * 1024 ** 3     # unpacked: a backup is never near this; a zip bomb is
MANIFEST = "manifest.json"


def _keys() -> dict:
    """{provider: key} for every provider holding one, wherever it is kept."""
    from aetheris import providers
    found = {}
    for name, settings in providers.load_state(force=True)["providers"].items():
        if isinstance(settings, dict) and isinstance(settings.get("api_key"), str) \
                and settings["api_key"].strip():
            found[name] = settings["api_key"]
    return found


def _files(relative: str) -> list:
    """The files under `relative` in the home - itself, if it is one - as
    paths relative to the home, in a stable order."""
    root = paths.state(relative)
    if os.path.isfile(root):
        return [relative]
    found = []
    for folder, dirs, names in os.walk(root):
        dirs.sort()
        for name in sorted(names):
            found.append(os.path.relpath(os.path.join(folder, name), paths.home()))
    return [path.replace(os.sep, "/") for path in found]


def present() -> list:
    """The parts this home has something of."""
    have = []
    for part in PARTS:
        if part.key == "api_keys":
            if _keys():
                have.append(part)
        elif any(_files(relative) for relative in part.paths):
            have.append(part)
    return have


def _providers_without_keys() -> str:
    with open(paths.state("providers.json"), encoding="utf-8-sig") as handle:
        data = json.load(handle)
    for settings in (data.get("providers") or {}).values():
        if isinstance(settings, dict):
            settings.pop("api_key", None)
            settings.pop("key_store", None)
    return json.dumps(data, indent=2, ensure_ascii=False)


def write(path: str, keys: list) -> list:
    """Write the parts named by `keys` into a zip at `path`, owner-only from
    its creation. Returns the keys written - those with something to write."""
    import zipfile
    chosen = [BY_KEY[key] for key in keys if key in BY_KEY]
    written = []
    # Created owner-only: chmodding afterwards leaves a moment it is readable.
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    if hasattr(os, "fchmod"):
        os.fchmod(descriptor, 0o600)    # a file already there kept its own mode
    try:
        _write_parts(descriptor, chosen, written)
    except BaseException:
        os.remove(path)                 # half a backup - maybe with keys in it
        raise
    return written


def _write_parts(descriptor: int, chosen: list, written: list) -> None:
    import zipfile
    with os.fdopen(descriptor, "wb") as raw, \
            zipfile.ZipFile(raw, "w", zipfile.ZIP_DEFLATED) as archive:
        for part in chosen:
            if part.key == "api_keys":
                keys_held = _keys()
                if keys_held:
                    archive.writestr(KEYS_FILE, json.dumps(keys_held, indent=2))
                    written.append(part.key)
                continue
            if part.key == "providers":
                if os.path.isfile(paths.state("providers.json")):
                    archive.writestr("providers.json", _providers_without_keys())
                    written.append(part.key)
                continue
            files = [name for relative in part.paths for name in _files(relative)]
            for name in files:
                archive.write(paths.state(*name.split("/")), name)
            if files:
                written.append(part.key)
        archive.writestr(MANIFEST, json.dumps({"aetheris": __version__, "parts": written},
                                              indent=2))


def _yes(answer) -> bool:
    return str(answer or "").strip().lower() in ("y", "yes")


def export(ask, choose, path: str = "") -> "str | None":
    """`/export`: the parts to take, chosen from a list; the secrets among them
    warned about and confirmed twice; then the file. Returns the path written,
    or None when nothing was. `choose(labels, descriptions)` returns the
    checked row numbers, or None for Esc; `ask` puts a question."""
    import datetime
    from aetheris.config import S
    offered = present()
    if not offered:
        print(f"  {S.GRAY}There is nothing in {paths.home()} to export yet.{S.R}\n")
        return None
    picked = choose([part.label for part in offered],
                    [" + ".join(part.paths) if part.paths else "from the keyring or "
                     "providers.json" for part in offered])
    if not picked:
        return None
    keys = [offered[index].key for index in picked]
    if not path:
        # a second backup the same day gets -2, then -3: an earlier one is never replaced
        stem = os.path.abspath(f"aetheris-backup-{datetime.date.today():%Y-%m-%d}")
        path, number = f"{stem}.zip", 2
        while os.path.exists(path):
            path, number = f"{stem}-{number}.zip", number + 1
    secrets = [BY_KEY[key].label for key in keys if BY_KEY[key].secret]
    if secrets:
        named = " and ".join(secrets)
        if not _yes(ask(f"  {S.WARN}⚠ This file will hold your {named} in plain text. Keep it "
                        f"private and delete it after importing. Go on? (y/N) ›{S.R} ")):
            print(f"  {S.GRAY}Nothing was written.{S.R}\n")
            return None
        if not _yes(ask(f"  {S.WARN}Write the {named} to {path} now? (y/N) ›{S.R} ")):
            print(f"  {S.GRAY}Nothing was written.{S.R}\n")
            return None
    write(path, keys)
    return path


def _safe(name: str) -> bool:
    """An entry name that stays inside the folder it is unpacked into."""
    if not name or name.startswith(("/", "\\")) or "\\" in name or ":" in name:
        return False
    return ".." not in name.split("/")


def _members(path: str) -> list:
    """The archive's entry names, every one checked. Raises ValueError for one
    that would leave the home - before anything is read, let alone written."""
    import zipfile
    with zipfile.ZipFile(path) as archive:
        infos = [info for info in archive.infolist() if not info.filename.endswith("/")]
    if sum(info.file_size for info in infos) > MAX_RESTORE_BYTES:
        raise ValueError("the archive unpacks too large to be a backup")
    names = [info.filename for info in infos]
    for name in names:
        if not _safe(name):
            raise ValueError(f"the archive has an entry outside its own folder: {name!r}")
    return names


def _entries(part: Part, names: list) -> list:
    if part.key == "api_keys":
        return [name for name in names if name == KEYS_FILE]
    return [name for name in names for relative in part.paths
            if name == relative or name.startswith(relative + "/")]


def read_parts(path: str) -> list:
    """The parts the archive at `path` holds. Raises ValueError for an unsafe
    entry name, and the zipfile's own errors for what is not an archive."""
    names = _members(path)
    return [part for part in PARTS if _entries(part, names)]


def _write_file(target: str, data: bytes, secret: bool) -> None:
    os.makedirs(os.path.dirname(target), exist_ok=True)
    mode = 0o600 if secret else 0o644
    descriptor = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
    if secret and hasattr(os, "fchmod"):
        os.fchmod(descriptor, mode)     # a file already there kept its own mode
    with os.fdopen(descriptor, "wb") as handle:
        handle.write(data)


def _read_json(archive, name: str) -> dict:
    try:
        data = json.loads(archive.read(name))
    except ValueError as error:
        raise ValueError(f"{name} in the archive is not valid JSON: {error}") from None
    if not isinstance(data, dict):
        raise ValueError(f"{name} in the archive is not a JSON object")
    return data


def _restore_providers(read: dict, keys: list, ask) -> bool:
    """Providers and keys go through the provider store, so a key lands in
    this machine's keyring where it has one. Returns whether anything changed."""
    from aetheris import providers
    from aetheris.config import S
    state = providers.load_state(force=True)
    changed = False
    if "providers" in keys:
        imported = read["providers.json"]
        incoming = imported.get("providers") or {}
        clash = [name for name in incoming if name in state["providers"]]
        if not clash or _yes(ask(f"  {S.WARN}Replace your settings for {', '.join(clash)}? "
                                 f"(y/N) ›{S.R} ")):
            for name, settings in incoming.items():
                if not isinstance(settings, dict):
                    continue
                kept = (state["providers"].get(name) or {}).get("api_key")
                state["providers"][name] = dict(settings)
                if kept:
                    state["providers"][name]["api_key"] = kept
            if imported.get("active"):
                state["active"] = imported["active"]
            changed = True
    if "api_keys" in keys:
        incoming = read[KEYS_FILE]
        clash = [name for name in incoming
                 if (state["providers"].get(name) or {}).get("api_key")]
        if not clash or _yes(ask(f"  {S.WARN}Replace the API keys you have for "
                                 f"{', '.join(clash)}? (y/N) ›{S.R} ")):
            for name, key in incoming.items():
                if isinstance(key, str) and key.strip():
                    state["providers"].setdefault(name, {})["api_key"] = key
            changed = True
    if changed:
        providers.save_state()
    return changed


def import_(ask, choose, path: str) -> list:
    """`/restore`: the parts to bring in, chosen from those the archive holds.
    A part that is already here is asked about first; a folder is merged, a no
    keeping every file already there. Returns the keys of the parts brought in."""
    import zipfile
    from aetheris.config import S
    offered = read_parts(path)
    if not offered:
        print(f"  {S.GRAY}There is nothing in {path} to restore.{S.R}\n")
        return []
    picked = choose([part.label for part in offered],
                    [" + ".join(part.paths) if part.paths else "into the keyring or "
                     "providers.json" for part in offered])
    if not picked:
        return []
    keys = [offered[index].key for index in picked]
    names = _members(path)
    risky = [BY_KEY[key].label for key in keys if key in RUNS_CODE]
    if risky and not _yes(ask(
            f"  {S.WARN}⚠ {', '.join(risky)} run programs, approve calls for you or decide "
            f"where your keys go on this machine - only restore a backup you made "
            f"yourself. Go on? (y/N) ›{S.R} ")):
        print(f"  {S.GRAY}Nothing was restored.{S.R}\n")
        return []
    paths.ensure_home()
    done = []
    with zipfile.ZipFile(path) as archive:
        # Read before anything is written: a part that will not parse stops it all.
        read = {}
        if "providers" in keys:
            read["providers.json"] = _read_json(archive, "providers.json")
        if "api_keys" in keys:
            read[KEYS_FILE] = _read_json(archive, KEYS_FILE)
        stored = [key for key in keys if key in ("providers", "api_keys")]
        if stored and _restore_providers(read, stored, ask):
            done.extend(stored)
        for key in keys:
            part = BY_KEY[key]
            if key in ("providers", "api_keys"):
                continue
            entries = _entries(part, names)
            there = [name for name in entries if os.path.exists(paths.state(*name.split("/")))]
            replace = not there or _yes(ask(f"  {S.WARN}Replace your {part.label.lower()} "
                                            f"({len(there)} file{'s' if len(there) != 1 else ''}"
                                            f" already here)? (y/N) ›{S.R} "))
            wrote = False
            for name in entries:
                if name in there and not replace:
                    continue
                _write_file(paths.state(*name.split("/")), archive.read(name), part.secret)
                wrote = True
            if wrote:
                done.append(key)
    if not done:
        print(f"  {S.GRAY}Nothing was restored - what is here was kept.{S.R}\n")
    return [key for key in keys if key in done]
