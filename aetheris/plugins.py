"""Plugins: Claude Code's installed plugins and local folders.

A plugin is a directory with `.claude-plugin/plugin.json` and, by convention,
`skills/`, `commands/`, `agents/`, `hooks/hooks.json` and `.mcp.json` - or the
paths its manifest names for them. Three sources are read:

* Claude Code's `~/.claude/plugins/installed_plugins.json` (version 2), filtered
  by `enabledPlugins` in its settings files - only with `CLAUDE_COMPAT`, and
  never written;
* plugins installed here from a marketplace or the directory (`marketplace`),
  in `~/.aetheris/plugins/installed_plugins.json`;
* folders added with `/plugin add`, kept in `~/.aetheris/plugins.json`.

A plugin runs hooks and MCP servers, so nothing from one is used until the
person has said yes (`trust.plugin_decision`, keyed by name, version and
folder: a new version, or the same one in another folder, is asked about again). A plugin whose folder is gone is listed with a
problem and is otherwise skipped quietly.
"""

import json
import os
from dataclasses import dataclass, field

from aetheris import atomic
from aetheris import config
from aetheris import paths
from aetheris import trust

CONVENTION = {"skills": "skills", "commands": "commands", "agents": "agents",
              "hooks": os.path.join("hooks", "hooks.json"), "mcp": ".mcp.json",
              "lsp": ".lsp.json"}


@dataclass
class Plugin:
    name: str
    version: str
    root: str
    source: str                 # "claude" | "market" | "local"
    enabled: bool = True        # Claude Code's switch; a local plugin is always enabled
    problem: str = ""
    manifest: dict = field(default_factory=dict, repr=False)
    manifest_file: str = ""     # a marketplace.json, when the manifest came from there

    @property
    def key(self) -> str:
        # The folder too: name and version are only what the folder says about
        # itself, and another folder claiming them must not inherit a "yes".
        root = os.path.normcase(os.path.realpath(self.root))
        return f"plugin:{self.name}@{self.version}@{root}"


def _json(path: str) -> dict:
    try:
        with open(path, "r", encoding="utf-8-sig") as handle:
            data = json.load(handle)
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def local_file() -> str:
    return paths.state("plugins.json")


def _manifest(root: str) -> dict:
    for name in (os.path.join(".claude-plugin", "plugin.json"), "plugin.json"):
        data = _json(os.path.join(root, name))
        if data:
            return data
    return {}


def _switches(path: str) -> dict:
    """`enabledPlugins` of one of Claude Code's settings files."""
    table = _json(path).get("enabledPlugins")
    return {str(k): v is True for k, v in table.items()} if isinstance(table, dict) else {}


def _user_switches() -> dict:
    return _switches(os.path.join(os.path.expanduser("~"), ".claude", "settings.json"))


def _project_settings() -> list[str]:
    return [os.path.abspath(os.path.join(".claude", name))
            for name in ("settings.json", "settings.local.json")]


def _enabled_map() -> dict:
    """`enabledPlugins` from Claude Code's settings; a later file overrides an earlier.

    A project's file came with the project. It may turn a plugin on, which has a
    question of its own; it turns off one the person has on only once trusted."""
    mine = _user_switches()
    merged = dict(mine)
    for path in _project_settings():
        table = _switches(path)
        if turned_off_by(path) and not trust.is_trusted(path):
            table = {key: on for key, on in table.items() if on or not mine.get(key)}
        merged.update(table)
    return merged


def turned_off_by(path: str) -> list[str]:
    """The plugins the person has on that a project's settings file turns off."""
    mine = _user_switches() if config.CLAUDE_COMPAT else {}
    return [key for key, on in _switches(path).items() if not on and mine.get(key)]


def _same(left, right) -> bool:
    return bool(left) and bool(right) and os.path.normcase(os.path.realpath(str(left))) \
        == os.path.normcase(os.path.realpath(str(right)))


def _marketplace_entry(key: str) -> tuple[dict, str]:
    """(the marketplace entry for an installed `name@marketplace`, its file), or ({}, "")."""
    name, _, market = key.partition("@")
    known = _json(os.path.join(os.path.expanduser("~"), ".claude", "plugins",
                               "known_marketplaces.json")).get(market)
    location = known.get("installLocation") if isinstance(known, dict) else None
    if not isinstance(location, str):
        return {}, ""
    path = os.path.join(location, ".claude-plugin", "marketplace.json")
    listed = _json(path).get("plugins")
    for entry in listed if isinstance(listed, list) else ():
        if isinstance(entry, dict) and entry.get("name") == name:
            return entry, path
    return {}, ""


COMPONENTS = ("commands", "agents", "skills")


def _merged(manifest: dict, entry: dict) -> tuple[dict, str]:
    """(the manifest Claude Code builds from plugin.json and the marketplace
    entry, a problem or "").

    No plugin.json: the entry is the manifest - how all of Claude Code's own
    *-lsp plugins are built. With one, `strict` (the default) adds the entry's
    commands, agents and skills to it; `strict: false` with components in both
    is the conflict Claude Code refuses."""
    if not entry:
        return manifest, ""
    if not manifest:
        return dict(entry), ""
    listed = [kind for kind in COMPONENTS if kind in entry]
    if not listed:
        return manifest, ""
    if entry.get("strict") is False:
        return manifest, ("both plugin.json and its marketplace entry list components "
                          f"({', '.join(listed)}), which Claude Code refuses")
    merged = dict(manifest)
    for kind in listed:
        merged[kind] = _as_list(manifest.get(kind)) + _as_list(entry[kind])
    return merged, ""


def _as_list(value) -> list:
    return [] if value is None else list(value) if isinstance(value, list) else [value]


def _build(name: str, root: str, source: str, enabled: bool, fallback: str = "",
           key: str = "", entry: dict = None) -> Plugin:
    manifest = _manifest(root) if os.path.isdir(root) else {}
    manifest_file = ""
    if entry is None and key and os.path.isdir(root):
        entry, manifest_file = _marketplace_entry(key)
    own = manifest
    manifest, conflict = _merged(own, entry or {})
    if manifest is own:
        manifest_file = ""      # plugin.json alone says what the plugin is
    version = str(manifest.get("version") or fallback or "0")
    problem = "" if os.path.isdir(root) else f"{root} is not there"
    problem = problem or conflict
    # Both are printed on the trust screen, and both come from the plugin.
    return Plugin(config.visible(str(name)), config.visible(version), root, source,
                  enabled, problem, manifest, manifest_file)


_cache: dict = {}


def _stamp(path: str):
    try:
        stat = os.stat(path)
    except OSError:
        return None
    return stat.st_mtime_ns, stat.st_size


def _inputs() -> list[str]:
    home = os.path.expanduser("~")
    return [os.path.join(home, ".claude", "plugins", "installed_plugins.json"),
            os.path.join(home, ".claude", "settings.json"),
            *_project_settings(), local_file(), marketplace_installed_file()]


def marketplace_installed_file() -> str:
    from aetheris import marketplace
    return marketplace.installed_file()


def discover() -> list[Plugin]:
    """Every plugin that applies to this project, trusted or not. Never raises.

    Read again only when a file it was built from changed: the "/" menu asks
    for it on every keypress, through commands.directories."""
    key = (bool(config.CLAUDE_COMPAT), os.getcwd(), tuple(_stamp(p) for p in _inputs()),
           tuple(trust.is_trusted(p) for p in _project_settings() if os.path.isfile(p)))
    if _cache.get("key") == key and all(_stamp(p) == s for p, s in _cache["watched"]):
        return list(_cache["found"])
    found = _discover()
    watched = [(path, _stamp(path)) for plugin in found
               for path in (plugin.root, os.path.join(plugin.root, ".claude-plugin", "plugin.json"),
                            os.path.join(plugin.root, "plugin.json"))
               + ((plugin.manifest_file,) if plugin.manifest_file else ())]
    _cache.update(key=key, found=list(found), watched=watched)
    return found


def _discover() -> list[Plugin]:
    found: list[Plugin] = []
    if config.CLAUDE_COMPAT:
        home = os.path.expanduser("~")
        installed = _json(os.path.join(home, ".claude", "plugins", "installed_plugins.json"))
        enabled = _enabled_map()
        table = installed.get("plugins")
        for key, entries in (table.items() if isinstance(table, dict) else ()):
            for entry in entries if isinstance(entries, list) else ():
                if not isinstance(entry, dict) or not isinstance(entry.get("installPath"), str):
                    continue
                if entry.get("scope", "user") != "user" and not _same(entry.get("projectPath"),
                                                                     os.getcwd()):
                    continue
                found.append(_build(str(key).split("@")[0], entry["installPath"], "claude",
                                    enabled.get(str(key), False), str(entry.get("version") or ""),
                                    str(key)))
                break
    from aetheris import marketplace
    for key, record in marketplace.installed().items():
        entry = record.get("entry") if isinstance(record.get("entry"), dict) else {}
        found.append(_build(key.split("@")[0], record["installPath"], "market", True,
                            str(record.get("version") or ""), key, entry))
    listed = _json(local_file()).get("local")
    for path in listed if isinstance(listed, list) else ():
        if isinstance(path, str):
            found.append(_build(_manifest(path).get("name") or os.path.basename(path.rstrip("/\\")),
                                path, "local", True))
    return found


def refused_before_1_4(plugin: Plugin) -> bool:
    """Undecided under its own key, but refused under the 1.3 one.

    A "no" saved before the folder was part of the key still holds - the key
    changing must not ask again what was refused. Only a "no": a "yes" under
    the old key is exactly what a twin inherited. The old key has no folder,
    so it holds for every folder with that name and version.
    """
    return trust.plugin_decision(plugin.key) is None and _refused_under_1_3(plugin)


def _refused_under_1_3(plugin: Plugin) -> bool:
    return trust.plugin_decision(f"plugin:{plugin.name}@{plugin.version}") is False


def before(plugin: Plugin) -> tuple:
    """(version, key, answer) of the version of this plugin asked about last, or
    ("", "", None) when there was none.

    The same plugin is one of that name installed in the same place: an update
    gets a folder beside the old one's, or keeps it. One that only has the name
    is somebody else's, and is not to pass for an update of what was approved.
    """
    def place(root: str) -> str:
        return os.path.normcase(os.path.realpath(root))

    for key, answer in reversed(trust.plugin_decisions().items()):
        name, _, rest = key.removeprefix("plugin:").partition("@")
        version, _, root = rest.partition("@")
        if (key.startswith("plugin:") and root and name == plugin.name and key != plugin.key
                and version != plugin.version
                and (place(root) == place(plugin.root)
                     or os.path.dirname(place(root)) == os.path.dirname(place(plugin.root)))):
            return version, key, answer
    return "", "", None


def state(plugin: Plugin) -> str:
    """problem | off | untrusted | on."""
    if plugin.problem:
        return "problem"
    # Read per keypress, so the old key only when the current one is silent:
    # one read of the trust file for a decided plugin, two at most.
    decision = trust.plugin_decision(plugin.key)
    if decision is None and _refused_under_1_3(plugin):
        decision = False
    if not plugin.enabled or decision is False:
        return "off"
    return "on" if decision is True else "untrusted"


def active() -> list[Plugin]:
    return [p for p in discover() if state(p) == "on"]


def undecided() -> list[Plugin]:
    return [p for p in discover() if state(p) == "untrusted"]


# The manifest keys that name more files of a kind, loaded with the default one
# (Claude Code's manifest reference: `hooks` and `mcpServers` merge).
_DECLARED = {"hooks": "hooks", "mcp": "mcpServers", "lsp": "lspServers"}


def _inside(path: str, root: str) -> bool:
    """Whether `path` is in `root`. On Windows two drives share no path, and
    `commonpath` raises for them: that is outside, not a crash."""
    try:
        return os.path.commonpath([path, root]) == root
    except ValueError:
        return False


def _declared(plugin: Plugin, kind: str) -> tuple[list, list]:
    """(files the manifest names for `kind`, what it declares that is not read here)."""
    value = plugin.manifest.get(_DECLARED.get(kind, ""))
    found, skipped = [], []
    root = os.path.realpath(plugin.root)
    for item in value if isinstance(value, list) else [] if value is None else [value]:
        if not isinstance(item, str):
            # Every official LSP plugin declares its server inline;
            # `lsp_servers` reads those, so they are not unused.
            if kind != "lsp" or not isinstance(item, dict):
                skipped.append(f"an inline {_DECLARED[kind]} object in plugin.json")
            continue
        if not item.endswith(".json"):
            skipped.append(f"{item} (only .json files are read)")
            continue
        path = os.path.realpath(os.path.join(root, item))
        if not _inside(path, root):
            skipped.append(f"{item} (outside the plugin's folder)")
        elif os.path.isfile(path) and path not in found:
            found.append(path)
    return found, skipped


def files(plugin: Plugin, kind: str) -> list[str]:
    """The `hooks` or `mcp` files a plugin provides: the default, then the declared."""
    default = os.path.join(plugin.root, CONVENTION[kind])
    found = [default] if os.path.isfile(default) else []
    return found + [p for p in _declared(plugin, kind)[0]
                    if os.path.realpath(default) != p]


def components(plugin: Plugin, kind: str) -> tuple[list, list]:
    """(where a plugin's skills, commands or agents are, what its manifest names
    for them that is not used).

    Claude Code's rules: `skills` adds folders to the default `skills/`;
    `commands` and `agents` replace `commands/` and `agents/`. Every path starts
    with ./ and stays inside the plugin's folder; a skills path is a folder of
    skill folders or one skill folder, an agents path is an .md file, and a
    commands path is either."""
    default = os.path.join(plugin.root, CONVENTION[kind])
    declared = plugin.manifest.get(kind)
    if declared is None:
        return ([default] if os.path.exists(default) else []), []
    found = [default] if kind == "skills" and os.path.isdir(default) else []
    if isinstance(declared, dict):
        return found, [f"a {kind} table in the manifest (only paths are read)"]
    skipped = []
    root = os.path.realpath(plugin.root)
    for item in _as_list(declared):
        if not isinstance(item, str):
            skipped.append(f"a {kind} entry that is not a path")
            continue
        if not item.startswith("./") and not (kind == "skills" and item == "."):
            skipped.append(f"{item} ({kind} paths start with ./)")
            continue
        path = os.path.realpath(os.path.join(root, item))
        if not _inside(path, root):
            skipped.append(f"{item} (outside the plugin's folder)")
        elif not os.path.exists(path):
            skipped.append(f"{item} (not there)")
        elif kind == "agents" and not (os.path.isfile(path) and path.lower().endswith(".md")):
            skipped.append(f"{item} (an agents path is an .md file)")
        elif kind == "skills" and not os.path.isdir(path):
            skipped.append(f"{item} (a skills path is a folder)")
        elif kind == "commands" and os.path.isfile(path) and not path.lower().endswith(".md"):
            skipped.append(f"{item} (a command is an .md file)")
        elif all(os.path.realpath(p) != path for p in found):
            found.append(path)
    return found, skipped


def unsupported(plugin: Plugin) -> list[str]:
    """What the plugin's manifest declares that is not used here, to say so."""
    return ([text for kind in _DECLARED for text in _declared(plugin, kind)[1]]
            + [text for kind in COMPONENTS for text in components(plugin, kind)[1]])


def contributes(plugin: Plugin) -> list[str]:
    return [kind for kind in CONVENTION
            if (bool(lsp_servers(plugin)[0]) if kind == "lsp" else
                files(plugin, kind) if kind in _DECLARED else
                components(plugin, kind)[0])]


# Claude Code's server config is a strict object: a key it does not know fails
# the server, so a plugin that works there fails here the same way.
LSP_FIELDS = frozenset((
    "command", "extensionToLanguage", "args", "transport", "env", "initializationOptions",
    "settings", "workspaceFolder", "startupTimeout", "shutdownTimeout", "requestTimeout",
    "restartOnCrash", "maxRestarts", "diagnostics"))


def lsp_problem(name: str, spec) -> str:
    """"" when `spec` is a valid LSP server config, else what is wrong with it."""
    if not isinstance(spec, dict):
        return f"LSP server {name}: not an object"
    unknown = sorted(set(spec) - LSP_FIELDS)
    if unknown:
        return f"LSP server {name}: unknown field {', '.join(unknown)}"
    command = spec.get("command")
    if not isinstance(command, str) or not command.strip():
        return f"LSP server {name}: command is required"
    if " " in command and not command.startswith("/"):
        return f"LSP server {name}: command has a space; put arguments in args"
    languages = spec.get("extensionToLanguage")
    if (not isinstance(languages, dict) or not languages
            or not all(isinstance(k, str) and k.startswith(".") and isinstance(v, str)
                       for k, v in languages.items())):
        return (f"LSP server {name}: extensionToLanguage needs at least one "
                "\".ext\": \"language\" entry")
    checks = {
        "args": lambda v: isinstance(v, list) and all(isinstance(a, str) for a in v),
        "transport": lambda v: v in ("stdio", "socket"),
        "env": lambda v: isinstance(v, dict) and all(isinstance(x, str) for x in v.values()),
        "workspaceFolder": lambda v: isinstance(v, str),
        "restartOnCrash": lambda v: isinstance(v, bool),
        "diagnostics": lambda v: isinstance(v, bool),
        "maxRestarts": lambda v: isinstance(v, int) and not isinstance(v, bool) and v >= 0,
    }
    for field in ("startupTimeout", "shutdownTimeout", "requestTimeout"):
        checks[field] = lambda v: isinstance(v, int) and not isinstance(v, bool) and v > 0
    for field, ok in checks.items():
        if field in spec and not ok(spec[field]):
            return f"LSP server {name}: {field} has the wrong type or value"
    return ""


def lsp_servers(plugin: Plugin) -> tuple[dict, list]:
    """(valid LSP server configs by name, problems), in Claude Code's order:
    `.lsp.json` first, then each `lspServers` entry; a later name replaces an
    earlier one."""
    maps, problems = [], []
    root = os.path.realpath(plugin.root)
    default = os.path.join(plugin.root, CONVENTION["lsp"])
    if os.path.isfile(default):
        maps.append(_json(default))
    value = plugin.manifest.get("lspServers")
    for item in value if isinstance(value, list) else [] if value is None else [value]:
        if isinstance(item, dict):
            maps.append(item)
        elif isinstance(item, str):
            path = os.path.realpath(os.path.join(root, item))
            if not item.endswith(".json"):
                problems.append(f"{item} (only .json files are read)")
            elif not _inside(path, root):
                problems.append(f"{item} (outside the plugin's folder)")
            elif os.path.realpath(default) != path:
                maps.append(_json(path))
    servers = {}
    for table in maps:
        for name, spec in table.items():
            said = lsp_problem(name, spec)
            if said:
                problems.append(said)
                servers.pop(name, None)
            else:
                servers[name] = spec
    return servers, problems


def contributions(kind: str) -> list[tuple[str, str]]:
    """(source label, path) of what trusted plugins contribute, e.g. dirs("skills").

    A commands or agents path may be one .md file, and a skills path one skill's folder."""
    if kind in _DECLARED:
        return [(f"plugin:{p.name}", path) for p in active() for path in files(p, kind)]
    return [(f"plugin:{p.name}", path) for p in active() for path in components(p, kind)[0]]


def root_of(path: str) -> str:
    """The folder of the trusted plugin a contributed file belongs to, or ""."""
    real = os.path.realpath(path)
    for plugin in active():
        if _inside(real, os.path.realpath(plugin.root)):
            return plugin.root
    return ""


def add_local(path: str) -> str:
    """Record a plugin folder. "" on success, otherwise what is wrong."""
    path = os.path.abspath(os.path.expanduser(path))
    if not os.path.isdir(path):
        return f"{path} is not a folder"
    listed = _json(local_file()).get("local")
    listed = [p for p in listed if isinstance(p, str)] if isinstance(listed, list) else []
    if path not in listed:
        listed.append(path)
    return _save_local(listed)


def remove_local(name: str) -> bool:
    """Forget the local plugin called `name`. False when there is none."""
    mine = [p for p in discover() if p.source == "local" and p.name == name]
    if not mine:
        return False
    keep = [p.root for p in discover() if p.source == "local" and p.name != name]
    _save_local(keep)
    return True


def _save_local(listed: list) -> str:
    try:
        paths.ensure_home()
        atomic.write_json(local_file(), {"local": listed})
    except Exception as error:
        return f"{local_file()} could not be written ({error})"
    return ""
