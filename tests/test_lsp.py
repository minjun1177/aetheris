"""LSP servers from plugins: Claude Code's `lspServers` format, the stdio client,
diagnostics after edits and the `lsp` tool.

HOME and AETHERIS_HOME are temp dirs, so the developer's real ~/.claude is never
read. The language server is `tests/fakes/fake_lsp.py`, run with this interpreter.
"""
import atexit
import contextlib
import io
import json
import os
import shutil
import sys
import tempfile
tempfile.tempdir = tempfile.mkdtemp(prefix="lsp-run-")  # every temp path below lands here
atexit.register(shutil.rmtree, tempfile.tempdir, ignore_errors=True)

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
HOME = tempfile.mkdtemp(prefix="lsp-home-")
os.environ["AETHERIS_HOME"] = HOME
os.environ["HOME"] = os.environ["USERPROFILE"] = HOME
from aetheris import config
config.SAVE_CHAT_HISTORY = False
config.MCP_ENABLED = False
config.CHANNEL_ENABLED = False
config.CLAUDE_COMPAT = True

from aetheris import plugins  # noqa: E402

failures = []


def check(label, ok, extra=""):
    if not ok:
        failures.append(label)
    print(f"  [{'ok  ' if ok else 'FAIL'}] {label}{f'  {extra}' if extra else ''}")


def write(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as handle:
        handle.write(text)
    return path


def quiet(function, *args):
    with contextlib.redirect_stdout(io.StringIO()) as out:
        result = function(*args)
    return result, out.getvalue()


PROJECT = tempfile.mkdtemp(prefix="lsp-project-")
os.chdir(PROJECT)
PROJECT = os.getcwd()
GO = {"command": "gopls", "extensionToLanguage": {".go": "go"}}


def plugin_with(name, manifest_extra=None, files=None):
    root = os.path.join(tempfile.mkdtemp(prefix="lsp-plugin-"), name)
    write(os.path.join(root, ".claude-plugin", "plugin.json"),
          json.dumps({"name": name, "version": "1.0.0", **(manifest_extra or {})}))
    for rel, data in (files or {}).items():
        write(os.path.join(root, rel), json.dumps(data))
    return plugins._build(name, root, "local", True)


print("config")
p = plugin_with("inline", {"lspServers": {"gopls": GO}})
servers, problems = plugins.lsp_servers(p)
check("an inline map is read", servers == {"gopls": GO} and problems == [], f"{servers} {problems}")
check("the plugin says it provides lsp", "lsp" in plugins.contributes(p), str(plugins.contributes(p)))
check("and the inline object is not reported as unused",
      not any("lspServers" in text for text in plugins.unsupported(p)), str(plugins.unsupported(p)))

p = plugin_with("order", {"lspServers": {"gopls": {**GO, "args": ["b"]}}},
                {".lsp.json": {"gopls": {**GO, "args": ["a"]}}})
check(".lsp.json first, a declared server of the same name replaces it",
      plugins.lsp_servers(p)[0]["gopls"]["args"] == ["b"], str(plugins.lsp_servers(p)))

p = plugin_with("array", {"lspServers": ["extra.json", {"pyright": {
    "command": "pyright-langserver", "args": ["--stdio"], "extensionToLanguage": {".py": "python"}}}]},
    {"extra.json": {"gopls": GO}})
check("an array of a path and an inline map", sorted(plugins.lsp_servers(p)[0]) == ["gopls", "pyright"],
      str(plugins.lsp_servers(p)))

p = plugin_with("only-file", files={".lsp.json": {"gopls": GO}})
check(".lsp.json alone", plugins.lsp_servers(p)[0] == {"gopls": GO})
check("no lsp, no contribution", "lsp" not in plugins.contributes(plugin_with("none")))


def problem_for(spec):
    servers, problems = plugins.lsp_servers(plugin_with("bad", {"lspServers": {"srv": spec}}))
    return "srv" in servers, " ".join(problems)


loaded, said = problem_for({**GO, "color": 1})
check("an unknown key fails the server", not loaded and "color" in said, said)
loaded, said = problem_for({**GO, "command": "go pls"})
check("a command with a space fails", not loaded and "command" in said, said)
check("unless it is an absolute path", problem_for({**GO, "command": "/opt/my tools/gopls"})[0])
loaded, said = problem_for({"command": "gopls"})
check("extensionToLanguage is required", not loaded and "extensionToLanguage" in said, said)
loaded, said = problem_for({**GO, "extensionToLanguage": {}})
check("and needs an entry", not loaded and "extensionToLanguage" in said, said)
loaded, said = problem_for({**GO, "extensionToLanguage": {"go": "go"}})
check("whose key starts with a dot", not loaded and "extensionToLanguage" in said, said)
for field, value in (("startupTimeout", 0), ("requestTimeout", True), ("shutdownTimeout", "5"),
                     ("maxRestarts", -1), ("diagnostics", "yes"), ("restartOnCrash", 1),
                     ("transport", "pipe"), ("args", "serve"), ("env", {"A": 1})):
    loaded, said = problem_for({**GO, field: value})
    check(f"a bad {field} fails the server", not loaded and field in said, said)
good = {**GO, "args": ["serve"], "transport": "socket", "env": {"A": "1"},
        "initializationOptions": {"x": 1}, "settings": {"y": 2}, "workspaceFolder": "/w",
        "startupTimeout": 1, "shutdownTimeout": 2, "requestTimeout": 3, "restartOnCrash": False,
        "maxRestarts": 0, "diagnostics": False}
check("every documented field is accepted", problem_for(good) == (True, ""), str(problem_for(good)))
check("LSP_FIELDS is the documented set", plugins.LSP_FIELDS == frozenset(good))

p = plugin_with("outside", {"lspServers": "../outside.json"})
servers, problems = plugins.lsp_servers(p)
check("a path outside the plugin is not read", servers == {} and any("outside" in t for t in problems),
      str(problems))
p = plugin_with("mcp-inline", {"mcpServers": {"x": {"command": "x"}}})
check("an inline mcpServers object is still reported as unused",
      any("mcpServers" in text for text in plugins.unsupported(p)), str(plugins.unsupported(p)))

print()
print("FAILED: " + ", ".join(failures) if failures else "all checks passed")
sys.exit(1 if failures else 0)
