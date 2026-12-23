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
            # Without its line end, a line is still being written.
            return [json.loads(line) for line in handle if line.endswith("\n")]
    except OSError:
        return []


def methods(log):
    return [c.get("method") for c in calls(log)]


def logged(log, method, count=1, seconds=3.0):
    """The fake writes its log when it reads a message, a moment after it is sent."""
    until = time.monotonic() + seconds
    while methods(log).count(method) < count and time.monotonic() < until:
        time.sleep(0.02)
    return methods(log).count(method) >= count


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
    if not restarts:
        check(f"{label}, saying what the server printed",
              "boom: the fake was told to crash" in server.problem, server.problem)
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
time.sleep(0.5)                                     # the reader sees the exit
check("and the reason stays the timeout, not the exit it caused",
      "did not start within 300 ms" in server.problem, server.problem)
server.close(1)

print("manager")
from aetheris import trust  # noqa: E402


def local_plugin(name, servers):
    root = os.path.join(tempfile.mkdtemp(prefix="lsp-local-"), name)
    write(os.path.join(root, ".claude-plugin", "plugin.json"),
          json.dumps({"name": name, "version": "1.0.0", "lspServers": servers}))
    check(f"plugin {name} added", plugins.add_local(root) == "")
    return next(p for p in plugins.discover() if p.name == name)


spec, MAIN_LOG = fake_spec(script={"diagnostics": {}})
main = local_plugin("fakes", {"fake": spec})
check("an untrusted plugin's server is not configured", lsp.configured() == {})
check("and server_for gives nothing", lsp.server_for("a.fk") is None)
trust.remember_plugin(main.key, True)
check("trusted, its extensions are configured",
      lsp.configured().get(".fk", ("", "", {}))[:2] == ("fakes", "fake"), str(lsp.configured()))
other_spec, other_log = fake_spec()
other = local_plugin("shadow", {"other": other_spec})
trust.remember_plugin(other.key, True)
check("the first plugin keeps an extension two claim", lsp.configured()[".fk"][1] == "fake")
check("and the conflict is named", any("fakes/fake" in c and "shadow/other" in c
                                       for c in lsp.conflicts()), str(lsp.conflicts()))
check("nothing has started yet", calls(MAIN_LOG) == [] and calls(other_log) == [])
check("server_for gives one shared server", lsp.server_for("a.fk") is lsp.server_for("b.FK"))

write(os.path.join(PROJECT, "a.fk"), "one\n")
server, file_uri, before = lsp.sync(os.path.join(PROJECT, "a.fk"))
lsp.sync(os.path.join(PROJECT, "a.fk"))
logged(MAIN_LOG, "textDocument/didSave")
opened = [c for c in calls(MAIN_LOG) if c.get("method") == "textDocument/didOpen"]
def on_disk(name):
    with open(os.path.join(PROJECT, name), encoding="utf-8", newline="") as handle:
        return handle.read()        # "one\r\n" on Windows: what is sent is what is there


check("the first sync opens the file once", len(opened) == 1
      and opened[0]["params"]["textDocument"] == {"uri": file_uri, "languageId": "fake",
                                                   "version": 1, "text": on_disk("a.fk")},
      str(opened))
check("an unchanged file sends no change",
      "textDocument/didChange" not in methods(MAIN_LOG), str(methods(MAIN_LOG)))
write(os.path.join(PROJECT, "a.fk"), "two\n")
lsp.sync(os.path.join(PROJECT, "a.fk"))
logged(MAIN_LOG, "textDocument/didSave", 2)
changed = [c for c in calls(MAIN_LOG) if c.get("method") == "textDocument/didChange"]
check("a changed file sends the full text as version 2", len(changed) == 1
      and changed[0]["params"]["textDocument"]["version"] == 2
      and changed[0]["params"]["contentChanges"] == [{"text": on_disk("a.fk")}], str(changed))
check("then didSave", methods(MAIN_LOG)[-1] == "textDocument/didSave", str(methods(MAIN_LOG)))

write(os.path.join(PROJECT, "pos.fk"), "한글 = foo\n😀x\n")
pos = os.path.join(PROJECT, "pos.fk")
# As Claude Code passes it: the column less one, in the UTF-16 units the
# server counts and its diagnostics show - [Line 10:23] is where it hovers.
check("a column goes to the server as Claude Code sends it",
      lsp.position(1, 6) == {"line": 0, "character": 5}, str(lsp.position(1, 6)))
check("after an emoji, in UTF-16 units as the server's own columns are",
      lsp.position(2, 3) == {"line": 1, "character": 2}, str(lsp.position(2, 3)))
check("past the end it is the server's to clamp", lsp.position(1, 99) ==
      {"line": 0, "character": 98}, str(lsp.position(1, 99)))

broken = local_plugin("broken", {"nobin": {"command": "no-such-lsp-xyz",
                                           "extensionToLanguage": {".bad": "bad"}}})
trust.remember_plugin(broken.key, True)
try:
    lsp.sync(os.path.join(PROJECT, "x.bad"))
    check("a missing binary fails the sync", False)
except lsp.LSPError:
    check("a missing binary fails the sync", True)
rows = {(plugin, name): state for plugin, name, _, state in lsp.status()}
check("status shows the running server", rows.get(("fakes", "fake")) == "running", str(rows))
check("and the missing binary", 'Executable not found in $PATH: "no-such-lsp-xyz"'
      in rows.get(("broken", "nobin"), ""), str(rows))
check("and the one not started", rows.get(("shadow", "other")) == "not started", str(rows))

lsp.shutdown()
check("shutdown ends the running servers", methods(MAIN_LOG)[-1] == "exit", str(methods(MAIN_LOG)))

print("diagnostics after edits")
config.AUTO_ALLOW = True
config.GIT_AUTO_COMMIT = False
from aetheris import diagnostics, tools  # noqa: E402
diagnostics.LINTERS = {".py": (diagnostics.LINTERS[".py"][-1],)}   # the shipped fallback
ERROR = {"range": {"start": {"line": 2, "character": 4}, "end": {"line": 2, "character": 5}},
         "severity": 1, "message": "undefined: x", "source": "fake", "code": "E1"}
HINT = {"range": {"start": {"line": 0, "character": 0}, "end": {"line": 0, "character": 1}},
        "severity": 3, "message": "a hint"}
UNUSED = {"range": {"start": {"line": 0, "character": 0}, "end": {"line": 0, "character": 1}},
          "severity": 4, "message": "unused import", "source": "fake"}
diag_spec, diag_log = fake_spec(script={"diagnostics": {"bad.dg": [ERROR, HINT]},
                                        "also": {"other.dg": [UNUSED]}})
diag_spec["extensionToLanguage"] = {".dg": "dg"}
quiet_spec, _ = fake_spec()
quiet_spec.update(extensionToLanguage={".nd": "nd"}, diagnostics=False)
silent_spec, _ = fake_spec("--no-publish")
silent_spec["extensionToLanguage"] = {".np": "np"}
editing = local_plugin("editing", {"diag": diag_spec, "quiet": quiet_spec, "silent": silent_spec,
                                   "pybroken": {"command": "no-such-lsp-xyz",
                                                "extensionToLanguage": {".py": "python"}}})
trust.remember_plugin(editing.key, True)

LEAD = ("[Diagnostics] The following diagnostic issues were detected. They are new, except "
        "that those in a file marked (elsewhere) may have been there before your edits, or your "
        "edits may have caused them:")
started = time.monotonic()
result = tools.dispatch_tool("write_file", {"filepath": "bad.dg", "content": "a\nb\nc x\n"})
check("a write is not held up for the server, and carries no diagnostics",
      "[Diagnostics]" not in result and time.monotonic() - started < 1.5, result[-200:])
check("the write happened", os.path.isfile("bad.dg"))
found, summary = lsp.late(3.0)
check("before the next request the new issues come, in Claude Code's words",
      found.startswith(LEAD + "\n\nbad.dg:\n") and "  ✘ [Line 3:5] undefined: x [E1] (fake)" in found,
      found)
check("every severity, a hint too", "  ℹ [Line 1:1] a hint" in found, found)
check("an issue in a file that was not edited is marked (elsewhere)",
      "other.dg (elsewhere):\n  ★ [Line 1:1] unused import (fake)" in found, found)
check("with a one-line summary", summary == "Found 3 new diagnostic issues in 2 files", summary)
check("each is told once", lsp.late(0.5) == ("", ""))
tools.dispatch_tool("write_file", {"filepath": "bad.dg", "content": "a\nb\nc x  \n"})
check("the same issues again are not new", lsp.late(3.0) == ("", ""))
tools.dispatch_tool("write_file", {"filepath": "good.dg", "content": "fine\n"})
check("a clean file brings nothing", lsp.late(3.0)[0] == "")

write(os.path.join(PROJECT, "q.nd"), "x\n")
check("diagnostics: false: the server takes no file",
      lsp.after_write([os.path.join(PROJECT, "q.nd")]) == [])

result = tools.dispatch_tool("write_file", {"filepath": "broken.py", "content": "def f(:\n"})
check("a file whose server cannot start still gets the linter",
      "[Diagnostics]" in result and "SyntaxError" in result, result[-300:])

tools.dispatch_tool("write_file", {"filepath": "s.np", "content": "x\n"})
started = time.monotonic()
said = lsp.late(0.5)
took = time.monotonic() - started
check("a server that never publishes costs a bounded wait", took < 2 and said == ("", ""),
      f"{took:.2f}s")

print("lsp tool")
from aetheris import claudecompat, permissions, toolspec  # noqa: E402
A_NAV, B_NAV = os.path.join(PROJECT, "a.nav"), os.path.join(PROJECT, "b.nav")
write(A_NAV, "use(f)\n")
write(B_NAV, "class Outer:\n    def inner(self): pass\n")


def where(line, character=0):
    point = {"line": line, "character": character}
    return {"start": point, "end": point}


B_URI = lsp.uri(B_NAV)
item = {"name": "f", "kind": 12, "uri": B_URI, "range": where(1, 4), "selectionRange": where(1, 4),
        "detail": "fn f()"}
nav_spec, nav_log = fake_spec(script={
    "diagnostics": {},
    "textDocument/definition": {"uri": B_URI, "range": where(0, 6)},
    "textDocument/implementation": [{"uri": B_URI, "range": where(1, 8)}],
    "textDocument/references": [{"uri": B_URI, "range": where(0)}] * 60
                               + [{"uri": lsp.uri(A_NAV), "range": where(0)}] * 60,
    "textDocument/hover": {"contents": {"kind": "markdown", "value": "**Outer** is a class"}},
    "textDocument/documentSymbol": [{"name": "Outer", "kind": 5, "range": where(0),
                                     "selectionRange": where(0), "children": [
                                         {"name": "inner", "kind": 6, "range": where(1),
                                          "detail": "fn(self)", "selectionRange": where(1)}]}],
    "workspace/symbol": [{"name": "Outer", "kind": 5, "containerName": "outer_mod",
                          "location": {"uri": B_URI, "range": where(0)}}],
    "textDocument/prepareCallHierarchy": [item],
    "callHierarchy/incomingCalls": [{"from": {**item, "name": "caller", "range": where(0),
                                              "selectionRange": where(0)},
                                     "fromRanges": [where(0)]}],
    "callHierarchy/outgoingCalls": [{"to": {**item, "name": "callee"}, "fromRanges": [where(1)]}],
})
nav_spec["extensionToLanguage"] = {".nav": "nav"}
nav = local_plugin("nav", {"nav": nav_spec})
trust.remember_plugin(nav.key, True)


def run(operation, path="a.nav", line=1, character=1, **extra):
    return tools.dispatch_tool("lsp", {"operation": operation, "filePath": path, "line": line,
                                       "character": character, **extra})


said = run("goToDefinition", line=1, character=5)
check("goToDefinition: Defined in", said == "Defined in b.nav:1:7", said)
asked = [c for c in calls(nav_log) if c.get("method") == "textDocument/definition"]
check("with the position converted to 0-based",
      asked and asked[-1]["params"]["position"] == {"line": 0, "character": 4}, str(asked[-1:]))
check("and the file opened first", "textDocument/didOpen" in methods(nav_log))
said = run("findReferences")
check("findReferences: grouped by file, files by name", said.startswith(
    "Found 120 references across 2 files:\n\na.nav:\n  Line 1:1\n"), said[:200])
check("and capped at 100", "... 20 more" in said and said.count("Line ") == 100, said[-120:])
asked = [c for c in calls(nav_log) if c.get("method") == "textDocument/references"]
check("and includes the declaration", asked[-1]["params"]["context"] == {"includeDeclaration": True})
check("hover: Hover info at", run("hover") == "Hover info at 1:1:\n\n**Outer** is a class",
      run("hover"))
check("documentSymbol: a tree with details", run("documentSymbol") ==
      "Document symbols:\nOuter (Class) - Line 1\n  inner (Method) fn(self) - Line 2",
      run("documentSymbol"))
check("goToImplementation: Implemented in", run("goToImplementation") == "Implemented in b.nav:2:9")
check("workspaceSymbol needs a query", "needs a query" in run("workspaceSymbol"))
said = run("workspaceSymbol", query="Out")
check("workspaceSymbol: grouped, with the container",
      said == "Found 1 symbol in workspace:\n\nb.nav:\n  Outer (Class) - Line 1 in outer_mod", said)
asked = [c for c in calls(nav_log) if c.get("method") == "workspace/symbol"]
check("with the query", asked[-1]["params"] == {"query": "Out"})
check("prepareCallHierarchy: the item and its detail", run("prepareCallHierarchy") ==
      "Call hierarchy item: f (Function) - b.nav:2 [fn f()]", run("prepareCallHierarchy"))
before = len(calls(nav_log))
said = run("incomingCalls")
order = [c.get("method") for c in calls(nav_log)[before:]]
check("incomingCalls prepares first", order.index("textDocument/prepareCallHierarchy")
      < order.index("callHierarchy/incomingCalls"), str(order))
check("and lists the callers with where they call",
      said == "Found 1 incoming call:\n\nb.nav:\n  caller (Function) - Line 1 [calls at: 1:1]", said)
check("outgoingCalls lists the callees with where from", run("outgoingCalls") ==
      "Found 1 outgoing call:\n\nb.nav:\n  callee (Function) - Line 2 [called from: 2:1]",
      run("outgoingCalls"))
check("an unknown operation names the nine", "goToDefinition" in run("rename")
      and run("rename").startswith("[Error]"))
write(os.path.join(PROJECT, "x.zz"), "x\n")
check("no server for the extension", "No language server handles .zz files." in run("hover", "x.zz"))
check("a server that cannot start says why", 'Executable not found' in run("hover", "broken.py"))
check("lsp is a hook name too", claudecompat.to_aetheris("LSP") == "lsp"
      and claudecompat.to_claude("lsp") == "LSP")
check("lsp is a reading tool", "lsp" in permissions._CLAUDE_GROUPS["Read"])

# An answer that is empty says why it may be, in Claude Code's words.
empty_spec, _ = fake_spec()
empty_spec["extensionToLanguage"] = {".em": "em"}
emptyp = local_plugin("empty", {"em": empty_spec})
trust.remember_plugin(emptyp.key, True)
write(os.path.join(PROJECT, "e.em"), "x\n")
for operation in ("goToDefinition", "findReferences", "hover", "documentSymbol",
                  "goToImplementation", "prepareCallHierarchy"):
    check(f"empty {operation}", run(operation, "e.em") == lsp.EMPTY[operation], run(operation, "e.em"))
check("empty workspaceSymbol", run("workspaceSymbol", "e.em", query="zz") == lsp.EMPTY["workspaceSymbol"])
for operation in ("incomingCalls", "outgoingCalls"):
    check(f"{operation} on no function", run(operation, "e.em") ==
          "No call hierarchy item found at this position", run(operation, "e.em"))
check("hover keeps the server's text as it is",
      lsp._format("hover", {"contents": {"value": "\n```rust\nfn f()\n```"}}, 3, 4)
      == "Hover info at 3:4:\n\n\n```rust\nfn f()\n```")
check("hover's empty answer is Claude Code's", lsp.EMPTY["hover"] ==
      "No hover information available. This may occur if the cursor is not on a symbol, "
      "or if the LSP server has not fully indexed the file.")

# Results in files git ignores are left out of references and symbol searches.
import subprocess  # noqa: E402
subprocess.run(["git", "init", "-q"], cwd=PROJECT, check=True)
write(os.path.join(PROJECT, ".gitignore"), "ignored/\n")
KEPT, HIDDEN = os.path.join(PROJECT, "kept.gi"), os.path.join(PROJECT, "ignored", "x.gi")
write(KEPT, "k\n")
write(HIDDEN, "h\n")
gi_spec, _ = fake_spec(script={
    "textDocument/references": [{"uri": lsp.uri(HIDDEN), "range": where(0)},
                                {"uri": lsp.uri(KEPT), "range": where(0)},
                                {"uri": lsp.uri(HIDDEN), "range": where(0)}],
    "workspace/symbol": [{"name": "h", "kind": 12,
                          "location": {"uri": lsp.uri(HIDDEN), "range": where(0)}}]})
gi_spec["extensionToLanguage"] = {".gi": "gi"}
gip = local_plugin("gitignore", {"gi": gi_spec})
trust.remember_plugin(gip.key, True)
said = run("findReferences", "kept.gi")
check("references in git-ignored files are left out, and counted",
      said == "Found 1 reference across 1 file:\n\nkept.gi:\n  Line 1:1\n\n"
              "Left out: 2 results in files that git ignores.", said)
check("all of them: nothing elsewhere", run("workspaceSymbol", "kept.gi", query="h") ==
      "Left out: 1 result in files that git ignores. Nothing was found elsewhere.",
      run("workspaceSymbol", "kept.gi", query="h"))

# As Claude Code keeps its servers out of its scratchpad: a server runs what is
# saved where it is pointed, and the harness's own folders are not the project.
own = os.path.join(HOME, "notes", "n.nav")
write(own, "x\n")
check("the harness's own folder is refused", lsp.OWN_FOLDER in run("hover", own), run("hover", own))
check("and its files are left to the linter", lsp.after_write([own]) == [])

outside = os.path.join(tempfile.mkdtemp(prefix="lsp-outside-"), "o.nav")
write(outside, "x\n")
asked_about = []
real_prompt = tools._approval_prompt
tools._approval_prompt = lambda *a, **k: asked_about.append(a) or False
before = len(calls(nav_log))
said = run("hover", outside)
tools._approval_prompt = real_prompt
check("a file outside the project is asked about, and refused",
      asked_about and "denied" in said and len(calls(nav_log)) == before, said)


def offered():
    return ("lsp" in [t["name"] for t in toolspec.native_schema()],
            '"lsp"' in toolspec.prompt_schema())


check("offered while a trusted plugin declares a server", offered() == (True, True))
active = plugins.active()
for plugin in active:
    trust.remember_plugin(plugin.key, False)
check("hidden when none does", offered() == (False, False))
for plugin in active:
    trust.remember_plugin(plugin.key, True)
lsp.shutdown()

print("/plugin and the trust screen")
from aetheris import app  # noqa: E402
rows = app._plugin_rows(nav)
check("the trust rows show the server's command",
      ("runs nav", " ".join([nav_spec["command"]] + nav_spec["args"])) in rows, str(rows))
check("and that it provides lsp", ("provides", "lsp") in rows, str(rows))
bad = plugin_with("badlsp", {"lspServers": {"srv": {**GO, "color": 1}}})
check("an invalid server is shown as a problem",
      any(label == "problem" and "color" in value for label, value in app._plugin_rows(bad)),
      str(app._plugin_rows(bad)))
_, shown = quiet(app._print_plugin, broken)
check("the detail view shows a server that did not start",
      "nobin" in shown and "Executable not found" in shown, shown)
_, shown = quiet(app._list_plugins)
check("the /plugin table shows each server's state",
      "nobin" in shown and 'Executable not found in $PATH: "no-such-lsp-xyz"' in shown
      and "fake" in shown, shown)
_, shown = quiet(app._print_plugin, other)
check("the shadowed plugin's view names the conflict", "shadowed by fakes/fake" in shown, shown)

print("review fixes")
# An edit must not wait on a server that is still starting for longer than
# LSP_DIAGNOSTICS_WAIT: the plugin set no startupTimeout, so it is never killed.
slow_spec, slow_log = fake_spec("--slow-start", "4")
slow_spec["extensionToLanguage"] = {".sl": "sl"}
slowp = local_plugin("slowstart", {"slow": slow_spec})
trust.remember_plugin(slowp.key, True)
config.LSP_DIAGNOSTICS_WAIT = 0.5
started = time.monotonic()
result = tools.dispatch_tool("write_file", {"filepath": "w.sl", "content": "x\n"})
took = time.monotonic() - started
check("a write waits at most LSP_DIAGNOSTICS_WAIT for a server still starting",
      took < 2.5 and result.startswith("[Success"), f"{took:.2f}s {result[:80]}")
config.LSP_DIAGNOSTICS_WAIT = 3.0
lsp.shutdown()

# A location outside the project is named, but its line is not read: that would
# be a read outside the project nobody was asked about.
SECRET = os.path.join(tempfile.mkdtemp(prefix="lsp-secret-"), "secret.nav")
write(SECRET, "TOP-SECRET-LINE\n")
out_spec, out_log = fake_spec(script={"diagnostics": {}, "textDocument/definition": {
    "uri": lsp.uri(SECRET), "range": where(0)}})
out_spec["extensionToLanguage"] = {".out": "out"}
outp = local_plugin("outside-def", {"out": out_spec})
trust.remember_plugin(outp.key, True)
write(os.path.join(PROJECT, "c.out"), "x\n")
said = run("goToDefinition", "c.out")
check("a definition outside the project is named without its line",
      "secret.nav:1:1" in said and "TOP-SECRET-LINE" not in said, said)
lsp.shutdown()

print("found with the real rust-analyzer")
# It asks the client to refresh its diagnostics: a request, answered with null.
spec, log = fake_spec("--ask-refresh")
server = lsp.Server("fake", spec, PLUGIN_ROOT, "p", PROJECT)
server.ensure()
time.sleep(0.3)
reply = [c for c in calls(log) if c.get("id") == "rf-1"]
check("a */refresh request is answered with null",
      reply and "result" in reply[0] and reply[0]["result"] is None and "error" not in reply[0],
      str(reply))
server.close(1)

# Its cargo check runs on save: a file opened for the first time is saved too.
write(os.path.join(PROJECT, "first.dg"), "x\n")
saves = methods(diag_log).count("textDocument/didSave")
lsp.sync(os.path.join(PROJECT, "first.dg"))
logged(diag_log, "textDocument/didSave", saves + 1)
sent = [(c.get("method"), (c.get("params") or {}).get("textDocument", {}).get("uri"))
        for c in calls(diag_log)]
opened_at = sent.index(("textDocument/didOpen", lsp.uri(os.path.join(PROJECT, "first.dg"))))
check("a first open is followed by didSave",
      ("textDocument/didSave", lsp.uri(os.path.join(PROJECT, "first.dg"))) in sent[opened_at:],
      str(sent[-3:]))

# It publishes [] at once and the real errors when its check ends, a second later.
prog_spec, prog_log = fake_spec("--progress-publish", "1.0",
                                script={"diagnostics": {"late.pg": [ERROR]}})
prog_spec["extensionToLanguage"] = {".pg": "pg"}
progp = local_plugin("progress", {"prog": prog_spec})
trust.remember_plugin(progp.key, True)
tools.dispatch_tool("write_file", {"filepath": "late.pg", "content": "a\nb\nc x\n"})
found, _ = lsp.late(3.0)
check("diagnostics that come when the server's work ends are waited for",
      "late.pg:\n  ✘ [Line 3:5] undefined: x [E1] (fake)" in found,
      f"{found!r} pending={lsp._pending} log={methods(prog_log)}")
check("with no file elsewhere, Claude Code's shorter lead",
      found.startswith("[Diagnostics] The following new diagnostic issues were detected:\n\n"),
      f"{found!r} pending={lsp._pending} log={methods(prog_log)}")
tools.dispatch_tool("write_file", {"filepath": "late.pg", "content": "changed\n"})
started = time.monotonic()
lsp.late(0.6)
took = time.monotonic() - started
check("but no longer than the wait given", took < 1.2, f"{took:.2f}s")
lsp.late(3.0)                                   # let that check end before the next section

print("fitting the existing flow")
real_sync = lsp.sync
lsp.sync = lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom"))
result = tools.dispatch_tool("write_file", {"filepath": "never.dg", "content": "x\n"})
lsp.sync = real_sync
check("a fault in the language server path never turns a write into an error",
      isinstance(result, str) and result.startswith("[Success"), str(result)[:200])

from aetheris import toolspin  # noqa: E402
check("lsp can move to the background like other slow calls", "lsp" in toolspin.MOVABLE)
spec, log = fake_spec("--silent", "textDocument/hover")
spec["extensionToLanguage"] = {".cx": "cx"}
cancelp = local_plugin("cancelling", {"cx": spec})
trust.remember_plugin(cancelp.key, True)
write(os.path.join(PROJECT, "c.cx"), "x\n")
import threading  # noqa: E402
stop = threading.Event()
threading.Timer(0.4, stop.set).start()
started = time.monotonic()
said = lsp.operate("hover", os.path.join(PROJECT, "c.cx"), 1, 1, cancel=stop)
took = time.monotonic() - started
asked = [c for c in calls(log) if c.get("method") == "textDocument/hover"]
time.sleep(0.2)
cancelled = [c for c in calls(log) if c.get("method") == "$/cancelRequest"]
check("a cancelled lsp call stops waiting", said.startswith("[Error]") and took < 1.5,
      f"{took:.2f}s {said}")
check("and tells the server", cancelled and asked
      and cancelled[0]["params"]["id"] == asked[0]["id"], str(cancelled))

from aetheris import sandbox  # noqa: E402
launched = []
real_popen = sandbox.popen
given = []
sandbox.popen = lambda command, writable=None, env=None, **kw: (
    launched.append(command) or given.append(writable) or real_popen(command, writable, env, **kw))
spec, log = fake_spec()
spec["extensionToLanguage"] = {".sb": "sb"}
sbp = local_plugin("sandboxed", {"sb": spec})
trust.remember_plugin(sbp.key, True)
write(os.path.join(PROJECT, "s.sb"), "x\n")
lsp.sync(os.path.join(PROJECT, "s.sb"))
sandbox.popen = real_popen
check("the server is started through the sandbox, as the linter is",
      launched and launched[0][-1] == spec["args"][-1], str(launched))
check("with its plugin data folder writable there",
      given and any(str(d).endswith(os.path.join("plugin-data", "sandboxed")) for d in given[0] or ()),
      str(given))

# A worktree sub-agent runs with the worktree as the working directory: its
# files get a server rooted there, not the main project's.
main_server = lsp.server_for(os.path.join(PROJECT, "a.fk"))
TREE = tempfile.mkdtemp(prefix="lsp-tree-")
os.chdir(TREE)
tree_server = lsp.server_for(os.path.join(TREE, "a.fk"))
os.chdir(PROJECT)
check("another project root gets its own server",
      tree_server is not main_server and tree_server.folder == os.path.realpath(TREE),
      f"{tree_server.folder if tree_server else None}")
shutil.rmtree(TREE)
lsp.server_for(os.path.join(PROJECT, "a.fk"))
check("and a server whose folder is gone is let go",
      all(server is not tree_server for server in lsp._servers.values()))
lsp.shutdown()

print("diagnostics later than the write's wait")
# rust-analyzer's first check comes after it indexes - seconds after a cold
# start, past what one write waits. Those go to the model once the reply's
# tool calls have run, before its next request.
import asyncio  # noqa: E402
from aetheris import llm_client, providers  # noqa: E402
late_spec, late_log = fake_spec("--progress-publish", "1.2",
                                script={"diagnostics": {"slow.lt": [ERROR], "turn.lt": [ERROR]}})
late_spec["extensionToLanguage"] = {".lt": "lt"}
latep = local_plugin("late", {"late": late_spec})
trust.remember_plugin(latep.key, True)
result = tools.dispatch_tool("write_file", {"filepath": "slow.lt", "content": "a\nb\nc x\n"})
check("a write comes back without them", "[Diagnostics]" not in result, result[-200:])
check("a server still at work when the wait ends is not reported yet", lsp.late(0.3) == ("", ""))
found, _ = lsp.late(3.0)
check("but asked again next time", "slow.lt:\n  ✘ [Line 3:5] undefined: x" in found, found)
check("and only once", lsp.late(0.5) == ("", ""))

# One server slow to start must not use up another's wait.
lazy_spec, _ = fake_spec("--slow-start", "4")
lazy_spec["extensionToLanguage"] = {".lz": "lz"}
lazyp = local_plugin("lazy", {"lazy": lazy_spec})
trust.remember_plugin(lazyp.key, True)
quick_spec, _ = fake_spec(script={"diagnostics": {"q.qk": [ERROR]}})
quick_spec["extensionToLanguage"] = {".qk": "qk"}
quickp = local_plugin("quick", {"quick": quick_spec})
trust.remember_plugin(quickp.key, True)
tools.dispatch_tool("write_file", {"filepath": "w.lz", "content": "x\n"})
tools.dispatch_tool("write_file", {"filepath": "q.qk", "content": "a\nb\nc x\n"})
started = time.monotonic()
found, _ = lsp.late(2.0)
took = time.monotonic() - started
check("a quick server reports while a slow one is still starting",
      "q.qk:\n  ✘ [Line 3:5] undefined: x" in found and took < 3.5, f"{took:.2f}s {found[:200]!r}")
tools.dispatch_tool("write_file", {"filepath": "w.lz", "content": "z\n"})
lsp.shutdown()
check("shutdown drops what stopped servers were still to tell", lsp._pending == {})
import inspect  # noqa: E402
check("what arrives after a reply ends is passed on before the person's next message",
      "lsp.late(0)" in inspect.getsource(app))


class Scripted(providers.Provider):
    name, label, needs_key = "scripted", "Scripted", False

    def __init__(self, replies):
        super().__init__({"model": "scripted-1"})
        self.replies, self.seen = list(replies), []

    def ready(self):
        return ""

    async def stream(self, messages, max_tokens=None, tools=None):
        self.seen.append([dict(m) for m in messages])
        yield {"text": self.replies.pop(0) if self.replies else "done."}
        yield {"done": True, "prompt_tokens": 1, "completion_tokens": 1,
               "total_seconds": 0.0, "eval_seconds": 0.0}


config.NATIVE_TOOLS = False
config.AUTO_VERIFY = False
config.LSP_DIAGNOSTICS_WAIT = 3.0
scripted = Scripted(['<tool_call>\n{"name": "write_file", "arguments": {"filepath": "turn.lt"}}\n'
                     '<content>\nq\nq\nq x\n</content>\n</tool_call>', "done."])
saved = providers._active
providers._active = scripted
try:
    with contextlib.redirect_stdout(io.StringIO()):
        asyncio.run(llm_client.chat_turn([{"role": "user", "content": "write it"}]))
finally:
    providers._active = saved
second = scripted.seen[1] if len(scripted.seen) > 1 else []
check("in a turn, a write's diagnostics reach the model's next request",
      any("turn.lt:\n  ✘ [Line 3:5] undefined: x" in str(m.get("content")) for m in second),
      str([str(m.get("content"))[:120] for m in second[-3:]]))
config.LSP_DIAGNOSTICS_WAIT = 3.0
lsp.shutdown()

print("push review")
# Waiting for a server that is still starting stops when the call is cancelled
# (Ctrl+C, or Ctrl+B handing it over), as a request already does.
hold_spec, _ = fake_spec("--slow-start", "8", requestTimeout=3000)
hold_spec["extensionToLanguage"] = {".ho": "ho"}
holdp = local_plugin("holding", {"hold": hold_spec})
trust.remember_plugin(holdp.key, True)
write(os.path.join(PROJECT, "h.ho"), "x\n")
stop = threading.Event()
threading.Timer(0.4, stop.set).start()
started = time.monotonic()
said = lsp.operate("hover", os.path.join(PROJECT, "h.ho"), 1, 1, cancel=stop)
took = time.monotonic() - started
check("a cancelled call stops waiting for a server still starting",
      said.startswith("[Error]") and took < 1.5, f"{took:.2f}s {said}")
check("which goes on starting, as Claude Code waits for it",
      lsp.server_for(os.path.join(PROJECT, "h.ho")).proc.poll() is None)
lsp.shutdown()

# The tool list is decided where it is rendered, not by whoever imported tools.py.
probe = subprocess.run(
    [sys.executable, "-I", "-c", "import sys; sys.path.insert(0, sys.argv[1]); "
     "from aetheris import subagent; print('\"lsp\"' in subagent.prompt(1, native=False))",
     os.path.dirname(os.path.dirname(os.path.abspath(__file__)))],
    env={**os.environ, "AETHERIS_HOME": tempfile.mkdtemp(), "HOME": tempfile.mkdtemp()},
    cwd=tempfile.mkdtemp(), capture_output=True, text=True, timeout=60)
check("a sub-agent's tool list leaves lsp out with no server, tools.py unimported",
      probe.stdout.strip() == "False", probe.stdout + probe.stderr[-300:])

# On Windows two paths on different drives have no common path: a declared
# file on another drive is a problem to list, not a crash of the listing.
real_commonpath = os.path.commonpath


def drives(paths):
    if any("other-drive" in str(p) for p in paths):
        raise ValueError("Paths don't have the same drive")
    return real_commonpath(paths)


p = plugin_with("drive", {"lspServers": ["other-drive.json", {"gopls": GO}],
                          "hooks": "other-drive.json"})
os.path.commonpath = drives
try:
    servers, problems = plugins.lsp_servers(p)
    unused = plugins.unsupported(p)
    survived = "gopls" in servers and any("other-drive" in t for t in problems) \
        and any("other-drive" in t for t in unused)
    said = f"{servers} {problems} {unused}"
except ValueError as error:
    survived, said = False, f"raised {error}"
finally:
    os.path.commonpath = real_commonpath
check("a declared file on another drive is listed as a problem", survived, said)

print("sonnet review")
# 1. A write is not held up behind an lsp call waiting for the same server to start.
slow2_spec, _ = fake_spec("--slow-start", "4")
slow2_spec["extensionToLanguage"] = {".s2": "s2"}
slow2 = local_plugin("slow-two", {"slow2": slow2_spec})
trust.remember_plugin(slow2.key, True)
write(os.path.join(PROJECT, "a.s2"), "x\n")
write(os.path.join(PROJECT, "b.s2"), "y\n")
waiting = threading.Thread(target=lsp.operate,
                           args=("hover", os.path.join(PROJECT, "a.s2"), 1, 1), daemon=True)
waiting.start()
time.sleep(0.4)
started = time.monotonic()
lsp.after_write([os.path.join(PROJECT, "b.s2")])
took = time.monotonic() - started
check("a write does not wait behind an lsp call that is starting the server", took < 1.0,
      f"{took:.2f}s")
lsp.shutdown()

# 2. A sub-agent has no turn end of its own to be told at: its files keep the linter.
config.SUBAGENT_DEPTH = 1
try:
    taken = lsp.after_write([os.path.join(PROJECT, "bad.dg")])
    pending_after = dict(lsp._pending)
finally:
    config.SUBAGENT_DEPTH = 0
check("a sub-agent's writes are left to the linter, and nothing waits for the parent",
      taken == [] and pending_after == {}, f"{taken} {pending_after}")

# 3. A server may spell a file's uri differently ("c++" raw, not "c%2B%2B").
raw_spec, _ = fake_spec("--raw-uri", script={"diagnostics": {"c++.oe": [ERROR]}})
raw_spec["extensionToLanguage"] = {".oe": "oe"}
rawp = local_plugin("raw-uri", {"raw": raw_spec})
trust.remember_plugin(rawp.key, True)
tools.dispatch_tool("write_file", {"filepath": "c++.oe", "content": "a\nb\nc x\n"})
started = time.monotonic()
found, _ = lsp.late(3.0)
took = time.monotonic() - started
check("the edited file is matched however the server spells its uri",
      "c++.oe:\n  ✘ [Line 3:5]" in found and "(elsewhere)" not in found, found)
check("without the wait for a publish that never matched", took < 0.9, f"{took:.2f}s")

# 4. A server that starts and dies at once: its files still get the linter.
from aetheris import diagnostics as _diag  # noqa: E402
_diag.LINTERS[".dz"] = _diag.LINTERS[".py"]
dying = local_plugin("dying", {"dz": {"command": sys.executable,
                                      "args": ["-c", "import sys, time; time.sleep(0.2); sys.exit(1)"],
                                      "extensionToLanguage": {".dz": "dz"}}})
trust.remember_plugin(dying.key, True)
tools.dispatch_tool("write_file", {"filepath": "broken.dz", "content": "def f(:\n"})
found, _ = lsp.late(3.0)
check("a server that dies leaves its files to the linter, late",
      "broken.dz" in found and "SyntaxError" in found, found)

# 5. A server writing a lot while it waits for an answer must not lock the pipe.
flood_spec, flood_log = fake_spec("--flood", "2000000")
flood_spec["extensionToLanguage"] = {".fl": "fl"}
floodp = local_plugin("flood", {"fl": flood_spec})
trust.remember_plugin(floodp.key, True)
write(os.path.join(PROJECT, "big.fl"), "x" * 1_500_000 + "\n")
done = []
syncing = threading.Thread(target=lambda: done.append(lsp.sync(os.path.join(PROJECT, "big.fl"))),
                           daemon=True)
syncing.start()
syncing.join(15)
# Sent, not queued: the server logs the didOpen only once it has read all of it.
check("a large file reaches a server that floods its output",
      bool(done) and logged(flood_log, "textDocument/didOpen", seconds=15), str(methods(flood_log)[-3:]))

# 5 (push review). A writer that can no longer write says so to the next caller.
def _try(call):
    try:
        return call()
    except Exception as error:      # the error is the result under test
        return error

# 5 (push review). A writer that can no longer write says so to the next caller.
spec, _ = fake_spec()
server = lsp.Server("fake", spec, PLUGIN_ROOT, "p", PROJECT)
server.ensure()


class Broken:
    def write(self, data):
        raise BrokenPipeError("the pipe is gone")

    def flush(self):
        pass


real_stdin, server.proc.stdin = server.proc.stdin, Broken()   # the process itself runs on
waited = []
asking = threading.Thread(target=lambda: waited.append(
    (time.monotonic(), _try(lambda: server.request("textDocument/hover", {})))), daemon=True)
started = time.monotonic()
asking.start()
asking.join(10)
check("a request already waiting fails as soon as the writer does",
      waited and waited[0][0] - started < 2 and isinstance(waited[0][1], lsp.LSPError),
      str(waited))
until = time.monotonic() + 5
while not server._outbox.broken and time.monotonic() < until:
    time.sleep(0.02)
try:
    server.notify("textDocument/didSave", {"textDocument": {"uri": "file:///x"}})
    check("once the writer has failed, a send says so at once", False)
except lsp.LSPError as error:
    check("once the writer has failed, a send says so at once",
          server.proc.poll() is None, str(error))
server.proc.stdin = real_stdin
server.close(1)

# 6 (push review). A publish without a uri is not filed under the working directory.
spec, _ = fake_spec()
server = lsp.Server("fake", spec, PLUGIN_ROOT, "p", PROJECT)
server._handle({"method": "textDocument/publishDiagnostics", "params": {"diagnostics": [ERROR]}})
check("a publish without a uri is dropped", server.diagnostics == {} and server.seq == 0,
      str(server.diagnostics))
lsp.shutdown()

print("marketplace entries")
# Claude Code's own *-lsp plugins install a folder with no plugin.json: the
# marketplace entry ("strict": false) is the whole manifest.
MARKET = os.path.join(HOME, ".claude", "plugins", "marketplaces", "mk")
CACHE = os.path.join(HOME, ".claude", "plugins", "cache", "mk")
rk_spec, rk_log = fake_spec()
rk_spec["extensionToLanguage"] = {".rk": "rk"}
entry_file = write(os.path.join(MARKET, ".claude-plugin", "marketplace.json"), json.dumps({
    "name": "mk", "plugins": [
        {"name": "rlsp", "version": "1.0.0", "source": "./plugins/rlsp", "strict": False,
         "lspServers": {"rk": rk_spec}},
        {"name": "ownmanifest", "version": "1.0.0", "source": "./plugins/own",
         "lspServers": {"ignored": {**GO, "extensionToLanguage": {".ig": "ig"}}}}]}))
write(os.path.join(HOME, ".claude", "plugins", "known_marketplaces.json"),
      json.dumps({"mk": {"installLocation": MARKET}}))
write(os.path.join(CACHE, "rlsp", "1.0.0", "README.md"), "no manifest here\n")
write(os.path.join(CACHE, "own", "1.0.0", ".claude-plugin", "plugin.json"),
      json.dumps({"name": "ownmanifest", "version": "1.0.0"}))
write(os.path.join(HOME, ".claude", "plugins", "installed_plugins.json"), json.dumps({
    "version": 2, "plugins": {
        "rlsp@mk": [{"scope": "user", "installPath": os.path.join(CACHE, "rlsp", "1.0.0"),
                     "version": "1.0.0"}],
        "ownmanifest@mk": [{"scope": "user", "installPath": os.path.join(CACHE, "own", "1.0.0"),
                            "version": "1.0.0"}]}}))
write(os.path.join(HOME, ".claude", "settings.json"), json.dumps({"enabledPlugins": {
    "rlsp@mk": True, "ownmanifest@mk": True}}))
found = {p.name: p for p in plugins.discover()}
check("a plugin without plugin.json takes its marketplace entry as manifest",
      "rlsp" in found and plugins.lsp_servers(found["rlsp"])[0].get("rk") == rk_spec,
      str(found.get("rlsp")))
check("and says where the manifest came from",
      os.path.realpath(found["rlsp"].manifest_file) == os.path.realpath(entry_file))
check("a plugin with its own plugin.json ignores the entry's lspServers",
      plugins.lsp_servers(found["ownmanifest"])[0] == {})
trust.remember_plugin(found["rlsp"].key, True)
check("trusted, its server is configured", lsp.configured().get(".rk", ("", ""))[:2] == ("rlsp", "rk"))
check("and its marketplace entry is refused to tools",
      tools._writes_harness_control("write_file", {"filepath": entry_file})[0] != "")

print()
print("FAILED: " + ", ".join(failures) if failures else "all checks passed")
sys.exit(1 if failures else 0)
