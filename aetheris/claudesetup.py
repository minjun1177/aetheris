"""Claude Code's own skills and MCP servers, followed as its plugins are.

With `CLAUDE_COMPAT` on, what a person set up in Claude Code works here too:
skills in `~/.claude/skills` and a project's `.claude/skills`, and MCP servers
added with `claude mcp add` - `~/.claude.json`, its user-scope `mcpServers` and
the local-scope ones under `projects[<this folder>]`. A project's `.mcp.json` is
not here: it is read already, as Aetheris's own project file.

Each one is asked about once, by name, in the start-up checklist the plugins
use: a server starts a command, and a skill is instructions the model follows.
The answer is kept beside the plugins' (`trust.plugin_decision`), so a "no"
holds until `/mcp enable` or `/skills enable`. One that is gone from Claude
Code is said once at start-up, and its answer forgotten. Claude Code's files
are never written.
"""

import hashlib
import json
import os
from dataclasses import dataclass, field

from aetheris import config
from aetheris import trust

PREFIXES = {"skill": "claude-skill:", "mcp": "claude-mcp:"}


@dataclass
class Item:
    kind: str                   # "skill" | "mcp"
    name: str
    where: str                  # the skill's file; the MCP server's config file
    spec: dict = field(default_factory=dict, repr=False)
    about: str = ""             # a skill's description; a server's command or URL
    scope: str = ""             # "" for the user's own; else the folder it belongs to
    body: str = field(default="", repr=False)      # a skill's instructions

    @property
    def key(self) -> str:
        # What it is, not only where: a server whose command changed, or a
        # skill whose text did - a `git pull` can rewrite one that came with a
        # clone - is asked about again, the way a changed project file is.
        if self.kind == "mcp":
            digest = hashlib.sha256(json.dumps(self.spec, sort_keys=True, default=str)
                                    .encode("utf-8")).hexdigest()[:16]
            scope = f"@{os.path.normcase(os.path.realpath(self.scope))}" if self.scope else ""
            return f"{PREFIXES['mcp']}{self.name}@{digest}{scope}"
        digest = _skill_digest(self.where)
        return (f"{PREFIXES['skill']}{self.name}@{digest}@"
                f"{os.path.normcase(os.path.realpath(self.where))}")

    @property
    def label(self) -> str:
        # A name comes from a folder or a file that may have arrived with a clone.
        return config.visible(f"Claude Code {'MCP server' if self.kind == 'mcp' else 'skill'} "
                              f"{self.name}")


# A skill's folder is read whole up to here: past it, the rest only by name
# and size, so a folder with a model checkpoint in it does not stall start-up.
_SKILL_HASH_BYTES = 8 * 1024 * 1024


def _skill_digest(skill_file: str) -> str:
    """A hash of a skill: its SKILL.md and every file beside it.

    The instructions tell the model to read or run the files that came with
    them, so a helper script that changed is as much a new skill as changed
    text - a `git pull` can swap either.
    """
    if os.path.basename(skill_file).upper() != "SKILL.MD":
        folder_files = [skill_file]
    else:
        root = os.path.dirname(skill_file)
        folder_files = []
        for here, dirs, files in os.walk(root):
            dirs[:] = sorted(d for d in dirs if d != ".git")
            folder_files += [os.path.join(here, name) for name in sorted(files)]
    digest, budget = hashlib.sha256(), _SKILL_HASH_BYTES
    try:
        for path in folder_files:
            digest.update(os.path.relpath(path, os.path.dirname(skill_file)).encode("utf-8", "replace"))
            size = os.path.getsize(path)
            digest.update(str(size).encode())
            if size <= budget:
                with open(path, "rb") as handle:
                    digest.update(handle.read())
                budget -= size
    except OSError:
        return "unreadable"
    return digest.hexdigest()[:16]


# (kind, name) of the ones whose answer `forget_gone` dropped because they
# changed - it runs before the checklist, which still wants to say "changed".
_changed: set = set()


def asked_before(item) -> bool:
    """Whether an answer was kept for an earlier spec or text of this same item."""
    if (item.kind, item.name) in _changed:
        return True
    prefix = f"{PREFIXES[item.kind]}{item.name}@"
    return any(key.startswith(prefix) and key != item.key for key in trust.plugin_decisions())


def claude_json() -> str:
    return os.path.join(os.path.expanduser("~"), ".claude.json")


def skill_dirs() -> list[tuple[str, str]]:
    """(source, directory) of Claude Code's skills; [] with CLAUDE_COMPAT off."""
    if not config.CLAUDE_COMPAT:
        return []
    return [("claude-project", os.path.abspath(os.path.join(".claude", "skills"))),
            ("claude", os.path.join(os.path.expanduser("~"), ".claude", "skills"))]


def _skills() -> list[Item]:
    from aetheris import skills
    found, seen = [], set()
    for source, directory in skill_dirs():
        for skill in skills.scan(source, directory):
            if skill["name"].lower() not in seen:
                seen.add(skill["name"].lower())
                found.append(Item("skill", skill["name"], skill["path"],
                                  about=skill["description"], body=skill["body"],
                                  scope="" if source == "claude" else os.getcwd()))
    return found


def _user_skill_dir() -> str:
    return os.path.normcase(os.path.realpath(
        os.path.join(os.path.expanduser("~"), ".claude", "skills"))) + os.sep


def _same_folder(left: str, right: str) -> bool:
    return os.path.normcase(os.path.realpath(left)) == os.path.normcase(os.path.realpath(right))


def _claude_json():
    """~/.claude.json as a dict; {} when there is none; None when it is there but
    cannot be read - Claude Code rewrites it often, and a read can land mid-write."""
    try:
        with open(claude_json(), "r", encoding="utf-8-sig") as handle:
            data = json.load(handle)
    except FileNotFoundError:
        return {}
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _servers(data=None) -> list[Item]:
    if not config.CLAUDE_COMPAT:
        return []
    data = _claude_json() if data is None else data
    if not data:
        return []
    tables = []
    projects = data.get("projects")
    for folder, entry in (projects.items() if isinstance(projects, dict) else ()):
        if isinstance(entry, dict) and _same_folder(folder, os.getcwd()):
            tables.append((folder, entry.get("mcpServers")))    # local scope wins, as in Claude Code
    tables.append(("", data.get("mcpServers")))
    found, seen = [], set()
    for scope, table in tables:
        for name, spec in (table.items() if isinstance(table, dict) else ()):
            if isinstance(spec, dict) and name not in seen:
                seen.add(name)
                about = spec.get("url") or " ".join(
                    [str(spec.get("command") or "")] + [str(a) for a in spec.get("args") or []])
                found.append(Item("mcp", str(name), claude_json(), dict(spec), about.strip(),
                                  scope=scope))
    return found


def items(kind: str = "") -> list[Item]:
    """Every Claude Code skill and MCP server that applies here, decided or not."""
    found = []
    if kind in ("", "skill"):
        found += _skills()
    if kind in ("", "mcp"):
        found += _servers()
    return found


def decision(item: Item):
    """True, False or None (never asked)."""
    return trust.plugin_decision(item.key)


def undecided() -> list[Item]:
    """The ones to ask about. A server one of Aetheris's own files already
    defines under that name is not: the first definition wins, so it would
    never run anyway."""
    from aetheris import mcp_client
    own = set()
    for source, path in mcp_client.config_paths():
        if source == "user" or (source == "project" and trust.is_trusted(path)):
            try:
                own |= set(mcp_client._read_config(path))
            except Exception:
                pass
    # Likewise a skill one of Aetheris's own skill folders already has.
    from aetheris import skills
    own_skills = {skill["name"].lower() for source, directory in skills.skill_dirs()
                  if not source.startswith("claude") and source in ("project", "user")
                  for skill in skills.scan(source, directory)}
    return [item for item in items() if decision(item) is None
            and not (item.kind == "mcp" and item.name in own)
            and not (item.kind == "skill" and item.name.lower() in own_skills)]


def remember(item: Item, trusted: bool) -> str:
    return trust.remember_plugin(item.key, trusted)


def find(kind: str, name: str) -> Item | None:
    lowered = name.lower()
    for item in items(kind):
        if item.name.lower() == lowered:
            return item
    return None


def forget_gone() -> list[str]:
    """Labels of what Claude Code no longer has, said once: their answers go.

    Only what this folder can see whole: the user's own, and this project's.
    Another project's skills, local-scope servers and project-scoped plugins
    are not here when Aetheris starts somewhere else, and that is not gone.
    Nothing is decided from a file that could not be read. By name: an answer
    kept for an older spec or text of one still there is pruned quietly, as
    it is asked about again under its new one.
    """
    if not config.CLAUDE_COMPAT:
        return []
    data = _claude_json()
    installed = _installed_plugin_names()
    here = os.path.normcase(os.path.realpath(os.getcwd()))
    judged = (_user_skill_dir(), os.path.join(here, ".claude", "skills") + os.sep)
    found = _skills() + (_servers(data) if data is not None else [])
    current = {item.key for item in found}
    names = {(item.kind, item.name) for item in found}
    theirs = os.path.normcase(os.path.realpath(
        os.path.join(os.path.expanduser("~"), ".claude", "plugins"))) + os.sep
    gone, stale = [], []
    for key, answer in trust.plugin_decisions().items():
        if key.startswith("plugin:") and key.count("@") >= 2:
            name, _, folder = key[len("plugin:"):].split("@", 2)
            if installed is not None and folder.startswith(theirs) and name not in installed:
                stale.append(key)
                if answer is True:
                    gone.append(f"Claude Code plugin {name}")
            continue
        for kind, prefix in PREFIXES.items():
            if not key.startswith(prefix) or key in current:
                continue
            name, _, rest = key[len(prefix):].partition("@")
            if kind == "mcp" and (data is None or ("@" in rest and rest.split("@", 1)[1] != here)):
                continue        # unreadable just now, or another project's
            if kind == "skill" and not rest.partition("@")[2].startswith(judged):
                continue        # another project's: not here is not gone
            stale.append(key)
            if (kind, name) in names:
                _changed.add((kind, name))
            if (kind, name) not in names and answer is True:
                gone.append(f"Claude Code {'MCP server' if kind == 'mcp' else 'skill'} {name}")
    if stale:
        trust.forget_plugins(stale)
    return sorted(set(gone))


def _installed_plugin_names():
    """Every plugin Claude Code has installed, in any scope; None when unreadable."""
    path = os.path.join(os.path.expanduser("~"), ".claude", "plugins", "installed_plugins.json")
    try:
        with open(path, "r", encoding="utf-8-sig") as handle:
            data = json.load(handle)
    except FileNotFoundError:
        return set()
    except (OSError, ValueError):
        return None
    table = data.get("plugins") if isinstance(data, dict) else None
    if not isinstance(table, dict):
        return None
    return {str(key).split("@")[0] for key in table}
