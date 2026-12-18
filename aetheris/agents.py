"""Custom subagents: Claude Code's `agents/*.md` files, usable through `spawn_agent`.

An agent file is a name, a description, an optional tool list and model, and a
system prompt as the body. Aetheris reads the same files Claude Code does, from
`.aetheris/agents` and `.claude/agents` in the project and the matching
directories in the home. The first directory that defines a name wins.

A project's files are somebody else's instructions the moment the repository is
cloned, so each one is used only after the person has trusted it (`trust.py`).
"""

import glob
import os
from dataclasses import dataclass

from aetheris import config
from aetheris import plugins
from aetheris import skills
from aetheris import toolspec
from aetheris import trust
from aetheris.claudecompat import to_aetheris

# The newest model of each family this build knows. `/v1/models` is not asked:
# resolving a name must not need the network.
FAMILIES = {"sonnet": "claude-sonnet-5-5", "opus": "claude-opus-5-5", "haiku": "claude-haiku-5-5"}


@dataclass
class Agent:
    name: str
    description: str
    tools: list | None
    model: str
    body: str
    path: str


def directories() -> list[tuple[str, str]]:
    """(source, directory), highest precedence first. `project` ones need trust."""
    home = os.path.expanduser("~")
    found = [("project", os.path.abspath(os.path.join(".aetheris", "agents"))),
             ("project", os.path.abspath(os.path.join(".claude", "agents"))),
             ("user", os.path.join(home, ".aetheris", "agents"))]
    if config.CLAUDE_COMPAT:
        found.append(("user", os.path.join(home, ".claude", "agents")))
    return found + plugins.contributions("agents")


def _translate(raw) -> tuple[list, list]:
    """(Aetheris tool names, the Claude Code names that mean nothing here)."""
    known = {tool.name for tool in toolspec.TOOLS}
    kept, unknown = [], []
    for name in skills._as_tool_list(raw):
        ours = to_aetheris(name)
        if ours in known or ours.startswith("mcp__"):
            kept.append(ours)
        else:
            unknown.append(name)
    return kept, unknown


def project_files() -> list[str]:
    """Every agent file under the project directories, trusted or not."""
    return [path for source, folder in directories() if source == "project"
            for path in sorted(glob.glob(os.path.join(glob.escape(folder), "*.md")))]


def discover() -> tuple[dict, list]:
    """({name: Agent}, problems). Never raises; a bad file is a problem line."""
    found: dict = {}
    problems: list = []
    for source, folder in directories():
        # A plugin's manifest names agent files one by one.
        listed = [folder] if os.path.isfile(folder) else \
            sorted(glob.glob(os.path.join(glob.escape(folder), "*.md")))
        for path in listed:
            if source == "project" and not trust.is_trusted(path):
                problems.append(f"{path} is not trusted, so it is not used")
                continue
            try:
                with open(path, "r", encoding="utf-8-sig") as handle:
                    meta, body = skills._parse_frontmatter(handle.read())
            except (OSError, UnicodeDecodeError) as error:
                problems.append(f"{path} could not be read ({error})")
                continue
            name = str(meta.get("name") or os.path.basename(path)[:-3]).strip()
            if not name or name in found:
                continue
            tools = None
            if meta.get("tools") not in (None, ""):
                tools, unknown = _translate(meta["tools"])
                if unknown:
                    problems.append(f"{name}: no Aetheris tool for {', '.join(unknown)} (dropped)")
            found[name] = Agent(
                name=name,
                description=" ".join(str(meta.get("description", "")).split()) or "(no description)",
                tools=tools, model=str(meta.get("model") or "").strip(),
                body=body.strip(), path=path)
    return found, problems


def resolve_model(spec: str) -> str:
    """The model to run an agent on: "" and "inherit" mean the current one."""
    from aetheris import providers
    spec = (spec or "").strip()
    family = spec.lower()
    if family in ("", "inherit"):
        return providers.current().model
    if family in FAMILIES:
        provider = providers.build("anthropic")
        if provider is not None and provider.api_key:
            return f"anthropic:{FAMILIES[family]}"
        print(f"  note: model '{spec}' needs an Anthropic API key; "
              "using the current model instead")
        return providers.current().model
    return spec


def catalog_prompt() -> str:
    """Names and descriptions, like the skills catalogue. "" when none exist."""
    found, _ = discover()
    if not found:
        return ""
    lines = ["\n### AVAILABLE AGENTS:",
             "Pre-written sub-agents. To use one, call `spawn_agent` with `agent` set to its name.",
             ""]
    for agent in found.values():
        desc = agent.description
        if len(desc) > skills.DESC_MAX_LENGTH:
            desc = desc[:skills.DESC_MAX_LENGTH - 1].rstrip() + "…"
        lines.append(f"- {agent.name}: {desc}")
    lines.append("")
    return "\n".join(lines)


def summary(path: str) -> list:
    """What trusting an agent file means, as approval-box rows."""
    try:
        with open(path, "r", encoding="utf-8-sig") as handle:
            meta, body = skills._parse_frontmatter(handle.read())
    except (OSError, UnicodeDecodeError) as error:
        return [("file", path), ("problem", f"cannot be read ({error})")]
    tools = _translate(meta["tools"])[0] if meta.get("tools") else None
    return [("file", path),
            ("tools", ", ".join(tools) if tools is not None else "all of the parent's"),
            ("model", str(meta.get("model") or "inherit")),
            ("instructions", body.strip().splitlines()[0][:100] if body.strip() else "(none)")]
