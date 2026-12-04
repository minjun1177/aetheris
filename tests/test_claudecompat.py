"""claudecompat: Claude Code's tool names, argument names and matchers, and permission rules written with them."""
import json
import os
import sys
import tempfile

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
check("to_claude takes the first Claude name", cc.to_claude("spawn_agent") == "Task"
      and cc.to_claude("run_cmd") == "Bash" and cc.to_claude("edit_file") == "Edit")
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
check("mcp__.*", cc.matcher_matches("mcp__.*", "mcp__s__t") and not cc.matcher_matches("mcp__.*", "run_cmd"))
check("fullmatch, not search", not cc.matcher_matches("Bas", "run_cmd"))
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
os.chdir(origin)

print()
if failures:
    print(f"{len(failures)} FAILURE(S): {failures}")
    sys.exit(1)
print("claudecompat checks passed")
