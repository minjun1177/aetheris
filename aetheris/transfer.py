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
    Part("settings", "Settings", ("settings.json",), False),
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
    return written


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
    path = path or os.path.abspath(
        f"aetheris-backup-{datetime.date.today():%Y-%m-%d}.zip")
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
