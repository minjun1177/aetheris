"""claudecompat: Claude Code's tool names, argument names and matchers, and permission rules written with them."""
import atexit
import json
import os
import shutil
import sys
import tempfile
tempfile.tempdir = tempfile.mkdtemp(prefix="claudecompat-run-")  # every temp path below lands here
atexit.register(shutil.rmtree, tempfile.tempdir, ignore_errors=True)

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
HOME = tempfile.mkdtemp(prefix="cc-home-")
os.environ["AETHERIS_HOME"] = HOME
os.environ["HOME"] = os.environ["USERPROFILE"] = HOME      # never the real ~/.claude
from aetheris import claudecompat as cc, config, permissions, trust   # noqa: E402

config.PERMISSIONS_ENABLED = True
failures = []


def check(label, ok, extra=""):
    if not ok:
        failures.append(label)
    print(f"  [{'ok  ' if ok else 'FAIL'}] {label}{f'  {extra}' if extra else ''}")


print("--- names, both ways ---")
for claude, (ours, _) in cc.TOOLS.items():
    check(f"{claude} -> {ours}", cc.to_aetheris(claude) == ours)
# Claude Code renamed Task to Agent and KillShell to TaskStop; hooks written
# today use the new names, older ones the old, and both must reach the tool.
check("to_claude gives Claude Code's current name", cc.to_claude("spawn_agent") == "Agent"
      and cc.to_claude("end_process") == "TaskStop"
      and cc.to_claude("run_cmd") == "Bash" and cc.to_claude("edit_file") == "Edit")
check("the old names still map", cc.to_aetheris("Task") == "spawn_agent"
      and cc.to_aetheris("KillShell") == "end_process" and cc.to_aetheris("KillBash") == "end_process")
check("TaskStop's task_id and the old shell_id both reach end_process",
      cc.input_from_hook("end_process", {"task_id": "s1"}) == {"session": "s1"}
      and cc.input_from_hook("end_process", {"shell_id": "s2"}) == {"session": "s2"})
check("unknown and mcp names are unchanged", cc.to_aetheris("mcp__x__y") == "mcp__x__y"
      and cc.to_claude("mcp__x__y") == "mcp__x__y" and cc.to_aetheris("run_cmd") == "run_cmd")

print("\n--- arguments ---")
sent = cc.input_for_hook("edit_file", {"filepath": "a.py", "old_content": "x", "new_content": "y"})
check("hook input has Claude's names and ours",
      sent["file_path"] == "a.py" and sent["old_string"] == "x" and sent["new_string"] == "y"
      and sent["filepath"] == "a.py", str(sent))
check("an unmapped tool keeps its arguments", cc.input_for_hook("mcp__a__b", {"q": 1}) == {"q": 1})
back = cc.input_from_hook("edit_file", {"file_path": "b.py", "new_string": "z", "bogus": 1})
check("updatedInput translates back, dropping unknown keys",
      back == {"filepath": "b.py", "new_content": "z"}, str(back))
check("Grep pattern is a regex", cc.input_from_hook("search_in_file", {"pattern": "a+"})
      == {"query": "a+", "is_regex": True})
check("round trip", cc.input_from_hook("run_cmd", cc.input_for_hook("run_cmd", {"command": "ls"}))
      == {"command": "ls"})

print("\n--- matchers ---")
check("empty and star match all", cc.matcher_matches("", "run_cmd") and cc.matcher_matches("*", "x"))
check("Edit|Write matches edit_file and write_file, not run_cmd",
      cc.matcher_matches("Edit|Write", "edit_file") and cc.matcher_matches("Edit|Write", "write_file")
      and not cc.matcher_matches("Edit|Write", "run_cmd"))
check("the Aetheris name matches too", cc.matcher_matches("run_cmd", "run_cmd"))
check("a matcher with the current name or the old one matches",
      all(cc.matcher_matches(m, "spawn_agent") for m in ("Agent", "Task", "Agent|Bash"))
      and all(cc.matcher_matches(m, "end_process") for m in ("TaskStop", "KillShell", "KillBash")))
check("mcp__.*", cc.matcher_matches("mcp__.*", "mcp__s__t") and not cc.matcher_matches("mcp__.*", "run_cmd"))
check("a plain name is exact: Bas is not Bash, Edit is not NotebookEdit",
      not cc.matcher_matches("Bas", "run_cmd") and not cc.matcher_matches("Edit", "edit_notebook")
      and cc.matcher_matches("MultiEdit", "multi_edit"))
check("a list may be split by commas, with spaces",
      cc.matcher_matches("Edit, Write", "write_file") and not cc.matcher_matches("Edit, Write", "run_cmd"))
check("a regex matches anywhere, as Claude Code's does",
      cc.matcher_matches("Edit.*", "edit_notebook") and cc.matcher_matches("^mcp__s", "mcp__s__t")
      and not cc.matcher_matches("^Edit$", "edit_notebook"))
check("a bad regex is an exact compare", not cc.matcher_matches("Bash(", "run_cmd")
      and cc.matcher_matches("Bash(", "Bash("))

print("\n--- permission rules in Claude names ---")
work = tempfile.mkdtemp(prefix="cc-work-")
origin = os.getcwd()
os.chdir(work)
path = os.path.join(work, ".permissions.json")
with open(path, "w", encoding="utf-8") as handle:
    json.dump({"deny": ["Bash(rm *)"], "allow": ["Read"]}, handle)
trust.remember(path, True)
permissions.load_rules(force=True)
check("Bash(rm *) denies run_cmd rm x", permissions.decide("run_cmd", {"command": "rm x"})[0] == "deny")
check("and not ls", permissions.decide("run_cmd", {"command": "ls"})[0] != "deny")
check("Read allows read_file", permissions.decide("read_file", {"filepath": "a"})[0] == "allow")
check("rule_problem still works", permissions.rule_problem("Bash()") != "")

print("\n--- Claude Code's path anchors and WebFetch domains ---")
# In Claude Code `//p` is absolute, `~/p` is in the home, `/p` is in the
# project, and WebFetch rules name a domain. Read as plain globs they matched
# nothing, so a deny copied from there denied nothing and said nothing.
with open(path, "w", encoding="utf-8") as handle:
    json.dump({"deny": ["Read(~/secret/**)", "Edit(/src/**)", "Read(//etc/aetheris-x)",
                        "WebFetch(domain:example.com)"],
               "allow": ["WebFetch(domain:*.python.org)"]}, handle)
trust.remember(path, True)
permissions.load_rules(force=True)
os.makedirs(os.path.join(HOME, "secret"), exist_ok=True)
check("Read(~/...) is the home", permissions.decide(
    "read_file", {"filepath": os.path.join(HOME, "secret", "a")})[0] == "deny")
check("Edit(/src/**) is the project's src", permissions.decide(
    "write_file", {"filepath": "src/a.py"})[0] == "deny")
check("and not a src deeper down", permissions.decide(
    "write_file", {"filepath": "lib/src/a.py"})[0] != "deny")
check("Read(//...) is absolute", permissions.decide(
    "read_file", {"filepath": "/etc/aetheris-x"})[0] == "deny")
for url in ("https://example.com", "https://example.com/a?b=1", "http://EXAMPLE.com:8080/x"):
    check(f"domain:example.com denies {url}", permissions.decide("get_url", {"url": url})[0] == "deny")
for url in ("https://notexample.com/", "https://example.com.evil.net/", "https://x.org/?u=example.com"):
    check(f"and not {url}", permissions.decide("get_url", {"url": url})[0] != "deny")
check("a domain allow with a wildcard allows a subdomain",
      permissions.decide("get_url", {"url": "https://docs.python.org/3/"})[0] == "allow")
check("but not the bare domain it does not name",
      permissions.decide("get_url", {"url": "https://python.org.evil.net/"})[0] != "allow")

# `/p` is anchored where the rule's file lives, as in Claude Code - not at
# whatever the working directory has become since (a sub-agent's worktree).
os.makedirs(os.path.join(work, "sub"), exist_ok=True)
os.chdir(os.path.join(work, "sub"))
check("after a chdir, Edit(/src/**) still covers the project's src", permissions.decide(
    "write_file", {"filepath": os.path.join(work, "src", "a.py")})[0] == "deny")
check("and not a src under the new directory", permissions.decide(
    "write_file", {"filepath": os.path.join(work, "sub", "src", "a.py")})[0] != "deny")
os.chdir(work)
with open(permissions.USER_CONFIG_FILE, "w", encoding="utf-8") as handle:
    json.dump({"deny": ["Read(/kept/**)"]}, handle)
permissions.load_rules(force=True)
user_dir = os.path.dirname(permissions.USER_CONFIG_FILE)
check("in the user file, /p is beside that file", permissions.decide(
    "read_file", {"filepath": os.path.join(user_dir, "kept", "a")})[0] == "deny")
check("and not in the project", permissions.decide(
    "read_file", {"filepath": os.path.join(work, "kept", "a")})[0] != "deny")
os.remove(permissions.USER_CONFIG_FILE)
os.chdir(origin)

print("\n--- a multi_edit comes back from a hook as it went ---")
from aetheris import tools as _tools      # noqa: E402
one = "a.py\n<<<<<<< SEARCH\nold\n=======\nnew\nlines\n>>>>>>> REPLACE\n"
told = cc.inputs_for_hook("multi_edit", {"edits": one})
check("the hook sees Claude Code's shape", told == [
    {"file_path": "a.py", "edits": [{"old_string": "old", "new_string": "new\nlines"}]}], str(told))
back = cc.input_from_hook("multi_edit", told[0])
check("handed back unchanged it is the same call",
      _tools._parse_edits(back.get("edits", ""))[0] == _tools._parse_edits(one)[0], str(back))

print()
if failures:
    print(f"{len(failures)} FAILURE(S): {failures}")
    sys.exit(1)
print("claudecompat checks passed")
