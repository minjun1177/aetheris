"""Claude Code's vocabulary - tool names, argument names, hook matchers - in one place.

Hooks, agents, plugins and permission rules written for Claude Code say `Bash`,
`file_path` and `Edit|Write`; Aetheris says `run_cmd`, `filepath` and `edit_file`.
Everything that reads a Claude Code file goes through here, so the mapping is
written once.
"""

import re

# Claude Code name -> (Aetheris tool, {claude argument: aetheris argument}).
# Where Claude Code renamed a tool, its current name comes first - that is the
# one a hook is told - and the old one, still accepted there, after it.
TOOLS: dict[str, tuple[str, dict[str, str]]] = {
    "Bash": ("run_cmd", {"command": "command", "run_in_background": "background"}),
    "BashOutput": ("read_background", {"bash_id": "job"}),
    # `shell_id` is TaskStop's deprecated spelling; `task_id` last, so it is
    # the one `input_for_hook` sends.
    "TaskStop": ("end_process", {"shell_id": "session", "task_id": "session"}),
    "KillShell": ("end_process", {"shell_id": "session"}),
    "KillBash": ("end_process", {"shell_id": "session"}),
    "Read": ("read_file", {"file_path": "filepath", "offset": "start_line", "limit": "limit"}),
    "Write": ("write_file", {"file_path": "filepath", "content": "content"}),
    "Edit": ("edit_file", {"file_path": "filepath", "old_string": "old_content",
                           "new_string": "new_content"}),
    "MultiEdit": ("multi_edit", {"edits": "edits"}),
    "Glob": ("find_files", {"pattern": "pattern"}),
    "Grep": ("search_in_file", {"pattern": "query", "glob": "glob"}),
    "LS": ("list_dir", {"path": "dirpath"}),
    "WebFetch": ("get_url", {"url": "url"}),
    "WebSearch": ("search_web", {"query": "query"}),
    "NotebookEdit": ("edit_notebook", {"notebook_path": "filepath", "new_source": "content"}),
    "TodoWrite": ("update_todos", {"todos": "todos"}),
    "Agent": ("spawn_agent", {"prompt": "task", "subagent_type": "agent"}),
    "Task": ("spawn_agent", {"prompt": "task", "subagent_type": "agent"}),
    "AskUserQuestion": ("get_user_input", {"questions": "questions"}),
    "Skill": ("use_skill", {"skill": "skill_name"}),
    "ExitPlanMode": ("submit_plan_for_approval", {}),
    "LSP": ("lsp", {"operation": "operation", "filePath": "file_path", "line": "line",
                    "character": "character", "query": "query"}),
}


def to_aetheris(name: str) -> str:
    entry = TOOLS.get(name)
    return entry[0] if entry else name


def to_claude(tool: str) -> str:
    for claude, (ours, _) in TOOLS.items():
        if ours == tool:
            return claude
    return tool


def _fields(tool: str) -> dict[str, str]:
    """{aetheris arg: claude arg} for a tool, from its first Claude name."""
    entry = TOOLS.get(to_claude(tool))
    return {ours: theirs for theirs, ours in entry[1].items()} if entry else {}


# Tools that write a file and have no counterpart there, or write several: a
# matcher for one of Claude Code's own writing tools covers them as well, or a
# guard on `Edit|Write` was stepped round by making the change with these.
WRITES_LIKE = {"multi_edit": ("Edit",), "copy_file": ("Write",), "move_file": ("Write",)}


def input_for_hook(tool: str, args: dict) -> dict:
    """The call's arguments with Claude's field names added; nothing is dropped."""
    out = dict(args)
    for ours, theirs in _fields(tool).items():
        if ours in args:
            out[theirs] = args[ours]
    if tool in ("copy_file", "move_file", "delete_file"):
        out["file_path"] = args.get("dst") or args.get("filepath") or ""
    return out


def inputs_for_hook(tool: str, args: dict) -> list:
    """The same, one for each file the call writes: a `multi_edit` changes several
    in one call, and a hook that looks at `file_path` looks at one."""
    if tool != "multi_edit":
        return [input_for_hook(tool, args)]
    from aetheris import tools
    files: dict = {}
    for path, old, new in tools._parse_edits(args.get("edits", ""))[0]:
        files.setdefault(path, []).append({"old_string": old, "new_string": new})
    return [{"file_path": path, "edits": edits} for path, edits in files.items()] or [dict(args)]


def input_from_hook(tool: str, updated: dict) -> dict:
    """Aetheris arguments from a hook's `updatedInput`; unknown keys are dropped."""
    if tool == "multi_edit" and isinstance(updated.get("edits"), list):
        blocks = [f"{updated.get('file_path')}\n<<<<<<< SEARCH\n{each.get('old_string', '')}\n"
                  f"=======\n{each.get('new_string', '')}\n>>>>>>> REPLACE"
                  for each in updated["edits"] if isinstance(each, dict)]
        return {"edits": "\n".join(blocks)} if updated.get("file_path") else {}
    entry = TOOLS.get(to_claude(tool))
    known = entry[1] if entry else {}
    out = {known[key]: value for key, value in updated.items() if key in known}
    if to_claude(tool) == "Grep" and "query" in out:
        out["is_regex"] = True
    return out


_PLAIN_MATCHER = re.compile(r"[A-Za-z0-9_\-\s,|]*")


def matcher_matches(matcher: str, tool: str) -> bool:
    """Claude Code's rule: names alone (letters, digits, `_`, `-`, spaces, `,`,
    `|`) are an exact list, so `Edit` is not `NotebookEdit`; anything else is a
    regular expression matched anywhere, so `Edit.*` finds it."""
    if matcher in ("", "*"):
        return True
    # Every Claude name of the tool: a matcher may use the current one or an old one.
    names = (tuple(claude for claude, (ours, _) in TOOLS.items() if ours == tool)
             + WRITES_LIKE.get(tool, ()) + (tool,))
    if _PLAIN_MATCHER.fullmatch(matcher):
        wanted = {part.strip() for part in re.split(r"[|,]", matcher) if part.strip()}
        return any(name in wanted for name in names)
    try:
        return any(re.search(matcher, name) for name in names)
    except re.error:
        return matcher in names
