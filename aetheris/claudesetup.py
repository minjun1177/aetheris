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

    @property
    def key(self) -> str:
        if self.kind == "mcp":
            # The spec, not the file: a server whose command changed is asked
            # about again, the way a changed project file is.
            digest = hashlib.sha256(json.dumps(self.spec, sort_keys=True, default=str)
                                    .encode("utf-8")).hexdigest()[:16]
            return f"{PREFIXES['mcp']}{self.name}@{digest}"
        return f"{PREFIXES['skill']}{self.name}@{os.path.normcase(os.path.realpath(self.where))}"

    @property
    def label(self) -> str:
        return f"Claude Code {'MCP server' if self.kind == 'mcp' else 'skill'} {self.name}"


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
                                  about=skill["description"]))
    return found


def _same_folder(left: str, right: str) -> bool:
    return os.path.normcase(os.path.realpath(left)) == os.path.normcase(os.path.realpath(right))


def _servers() -> list[Item]:
    if not config.CLAUDE_COMPAT:
        return []
    path = claude_json()
    try:
        with open(path, "r", encoding="utf-8-sig") as handle:
            data = json.load(handle)
    except (OSError, ValueError):
        return []
    if not isinstance(data, dict):
        return []
    tables = []
    projects = data.get("projects")
    for folder, entry in (projects.items() if isinstance(projects, dict) else ()):
        if isinstance(entry, dict) and _same_folder(folder, os.getcwd()):
            tables.append(entry.get("mcpServers"))      # local scope wins, as in Claude Code
    tables.append(data.get("mcpServers"))
    found, seen = [], set()
    for table in tables:
        for name, spec in (table.items() if isinstance(table, dict) else ()):
            if isinstance(spec, dict) and name not in seen:
                seen.add(name)
                about = spec.get("url") or " ".join(
                    [str(spec.get("command") or "")] + [str(a) for a in spec.get("args") or []])
                found.append(Item("mcp", str(name), path, dict(spec), about.strip()))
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
        if source in ("project", "user"):
            try:
                own |= set(mcp_client._read_config(path))
            except Exception:
                pass
    return [item for item in items() if decision(item) is None
            and not (item.kind == "mcp" and item.name in own)]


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

    By name: an answer kept for an older spec of a server that is still there
    is pruned quietly, since that server is asked about again under its new one.
    A plugin counts as Claude Code's when its folder is under its plugins
    folder; one only switched off there is still installed, so not gone.
    """
    if not config.CLAUDE_COMPAT:
        return []
    from aetheris import plugins
    found = items()
    current = {item.key for item in found}
    names = {(item.kind, item.name) for item in found}
    installed = {plugin.name for plugin in plugins.discover()}
    theirs = os.path.normcase(os.path.realpath(
        os.path.join(os.path.expanduser("~"), ".claude", "plugins"))) + os.sep
    gone, stale = [], []
    for key, answer in trust.plugin_decisions().items():
        if key.startswith("plugin:") and key.count("@") >= 2:
            name, _, folder = key[len("plugin:"):].split("@", 2)
            if folder.startswith(theirs) and name not in installed:
                stale.append(key)
                if answer is True:
                    gone.append(f"Claude Code plugin {name}")
            continue
        for kind, prefix in PREFIXES.items():
            if key.startswith(prefix) and key not in current:
                name = key[len(prefix):].split("@", 1)[0]
                stale.append(key)
                if (kind, name) not in names and answer is True:
                    gone.append(f"Claude Code {'MCP server' if kind == 'mcp' else 'skill'} {name}")
    if stale:
        trust.forget_plugins(stale)
    return sorted(set(gone))
