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

print("server")
import time  # noqa: E402
from aetheris import lsp  # noqa: E402
FAKE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fakes", "fake_lsp.py")
_logs = iter(range(1000))


def fake_spec(*flags, script=None, **extra):
    log = os.path.join(tempfile.gettempdir(), f"calls-{next(_logs)}.jsonl")
    args = [FAKE, "--log", log, *flags]
    if script is not None:
        args += ["--script", write(log + ".script.json", json.dumps(script))]
    return {"command": sys.executable, "args": args,
            "extensionToLanguage": {".fk": "fake"}, **extra}, log


def calls(log):
    try:
        with open(log, encoding="utf-8") as handle:
            return [json.loads(line) for line in handle]
    except OSError:
        return []


def methods(log):
    return [c.get("method") for c in calls(log)]


PLUGIN_ROOT = tempfile.mkdtemp(prefix="lsp-root-")
resolved = lsp.resolve({"command": "${CLAUDE_PLUGIN_ROOT}/bin/srv",
                        "args": ["--data", "${CLAUDE_PLUGIN_DATA}", "${CLAUDE_PROJECT_DIR}"],
                        "env": {"R": "${CLAUDE_PLUGIN_ROOT}"},
                        "workspaceFolder": "${CLAUDE_PROJECT_DIR}/sub",
                        "extensionToLanguage": {".fk": "fake"}}, PLUGIN_ROOT, "my plugin", PROJECT)
data_dir = resolved["args"][1]
check("placeholders resolve in command, args, env and workspaceFolder",
      resolved["command"] == f"{PLUGIN_ROOT}/bin/srv" and resolved["args"][2] == PROJECT
      and resolved["env"] == {"R": PLUGIN_ROOT} and resolved["workspaceFolder"] == f"{PROJECT}/sub",
      str(resolved))
check("CLAUDE_PLUGIN_DATA is a folder under the Aetheris home, made on first use",
      data_dir.startswith(HOME) and os.path.isdir(data_dir), data_dir)

spec, log = fake_spec("--ask-config", script={"textDocument/hover": {"contents": "hi"}},
                      initializationOptions={"opt": 1}, settings={"fake": {"option": 7}})
server = lsp.Server("fake", spec, PLUGIN_ROOT, "p", PROJECT)
server.ensure()
check("a request gets the server's answer",
      server.request("textDocument/hover", {}) == {"contents": "hi"})
seen = calls(log)
check("initialize, then initialized", methods(log)[:2] == ["initialize", "initialized"], str(methods(log)))
init = seen[0]["params"]
check("rootUri is the project", init.get("rootUri") == lsp.uri(PROJECT), init.get("rootUri"))
check("initializationOptions are passed", init.get("initializationOptions") == {"opt": 1})
check("settings go out as didChangeConfiguration",
      any(c.get("method") == "workspace/didChangeConfiguration"
          and c["params"] == {"settings": {"fake": {"option": 7}}} for c in seen))
time.sleep(0.3)
answer = [c for c in calls(log) if c.get("id") == "cfg-1"]
check("workspace/configuration is answered from settings",
      answer and answer[0].get("result") == [7, None], str(answer))
check("state is running", server.state == "running", f"{server.state} {server.problem} {list(server.log_tail)}")
server.close(2)
check("close sends shutdown and exit", methods(log)[-2:] == ["shutdown", "exit"], str(methods(log)))
check("and the process is gone", server.proc is None or server.proc.poll() is not None)

spec, log = fake_spec("--banner", script={"textDocument/hover": {"contents": "ok"}})
server = lsp.Server("fake", spec, PLUGIN_ROOT, "p", PROJECT)
server.ensure()
check("a banner on stdout does not break the stream",
      server.request("textDocument/hover", {}) == {"contents": "ok"})
server.close(1)

spec, log = fake_spec("--silent", "textDocument/hover", requestTimeout=300)
server = lsp.Server("fake", spec, PLUGIN_ROOT, "p", PROJECT)
server.ensure()
started = time.monotonic()
try:
    server.request("textDocument/hover", {})
    check("a request the server never answers times out", False)
except lsp.LSPError as error:
    took = time.monotonic() - started
    check("a request the server never answers times out", 0.25 < took < 3, f"{took:.2f}s {error}")
server.close(1)

for label, extra, restarts in (("restarts after a crash", {}, 1),
                               ("maxRestarts 0 leaves it failed", {"maxRestarts": 0}, 0),
                               ("restartOnCrash false leaves it failed", {"restartOnCrash": False}, 0)):
    spec, log = fake_spec("--crash", "textDocument/hover", **extra)
    server = lsp.Server("fake", spec, PLUGIN_ROOT, "p", PROJECT)
    server.ensure()
    try:
        server.request("textDocument/hover", {})
        crashed = False
    except lsp.LSPError:
        crashed = True
    time.sleep(0.2)
    try:
        server.ensure()
        again = True
    except lsp.LSPError:
        again = False
    check(label, crashed and again == bool(restarts) and server.restarts == restarts
          and (again or server.state == "failed"),
          f"crashed={crashed} again={again} restarts={server.restarts} state={server.state}")
    server.close(1)

spec, log = fake_spec()
spec["command"] = "no-such-lsp-xyz"
server = lsp.Server("fake", spec, PLUGIN_ROOT, "p", PROJECT)
try:
    server.ensure()
    check("a missing binary is named", False)
except lsp.LSPError as error:
    check("a missing binary is named",
          str(error) == 'Executable not found in $PATH: "no-such-lsp-xyz"', str(error))
check("and recorded as the problem", "no-such-lsp-xyz" in server.problem)

os.environ["OPENAI_API_KEY"] = "sk-not-for-servers-1234567890"
spec, log = fake_spec("--echo-env")
server = lsp.Server("fake", spec, PLUGIN_ROOT, "p", PROJECT)
server.ensure()
names = server.request("textDocument/hover", {})["contents"].split()
check("the server gets no provider key", "OPENAI_API_KEY" not in names)
check("and gets the plugin variables", {"CLAUDE_PLUGIN_ROOT", "CLAUDE_PLUGIN_DATA",
                                         "CLAUDE_PROJECT_DIR"} <= set(names))
server.close(1)
del os.environ["OPENAI_API_KEY"]

spec, log = fake_spec("--slow-start", "5", startupTimeout=300)
server = lsp.Server("fake", spec, PLUGIN_ROOT, "p", PROJECT)
started = time.monotonic()
try:
    server.ensure()
    check("startupTimeout stops a slow server", False)
except lsp.LSPError:
    check("startupTimeout stops a slow server",
          time.monotonic() - started < 3 and server.proc.poll() is not None)
server.close(1)

print()
print("FAILED: " + ", ".join(failures) if failures else "all checks passed")
sys.exit(1 if failures else 0)
