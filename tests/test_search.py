"""`search_in_file` searches the project, not everything under the directory.

It used to open every file below the working directory. A search for a
function name spent its hundred results on `dist/`, a lock file and a minified
bundle, and a small model reads the first page of results as the answer. So
what is checked is what it leaves out - ignored files, binaries - and the two
ways to narrow or widen it: a glob, and lines of context. ripgrep and the
Python fallback must say the same thing, so both are run where ripgrep exists
(on PATH, or named by AETHERIS_TEST_RG).
"""
import atexit
import os
import shutil
import subprocess
import sys
import tempfile
tempfile.tempdir = tempfile.mkdtemp(prefix="search-run-")  # every temp path below lands here
atexit.register(shutil.rmtree, tempfile.tempdir, ignore_errors=True)

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("AETHERIS_HOME", tempfile.mkdtemp(prefix="search-home-"))

from aetheris import config          # noqa: E402
config.MCP_ENABLED = False
config.SAVE_CHAT_HISTORY = False
from aetheris import tools           # noqa: E402

failures = []


def check(label, ok, extra=""):
    if not ok:
        failures.append(label)
    print(f"  [{'ok  ' if ok else 'FAIL'}] {label}{f'  {extra}' if extra else ''}")


def write(root, name, text, mode="w"):
    path = os.path.join(root, name)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, mode, **({} if "b" in mode else {"encoding": "utf-8"})) as handle:
        handle.write(text)


root = tempfile.mkdtemp(prefix="search-")
subprocess.run(["git", "init", "-q"], cwd=root)
write(root, ".gitignore", "dist/\n*.log\n")
write(root, "src/app.py", "import os\n\ndef find_me():\n    return 1\n\n\n# find_me again\n")
write(root, "src/util.ts", "export function find_me() {}\n")
write(root, "docs/notes.md", "line 1\nline 2\nfind_me in prose\nline 4\nline 5\n")
write(root, "dist/bundle.js", "function find_me(){}" * 3 + "\n")
write(root, "debug.log", "find_me was called\n")
write(root, "blob.bin", b"\x00\x01find_me\x00", mode="wb")
write(root, "untracked_new.py", "find_me = 2\n")      # untracked but not ignored
subprocess.run(["git", "add", ".gitignore", "src", "docs"], cwd=root)

here = os.getcwd()
os.chdir(root)

backends = [("python", lambda: "")]
rg = os.environ.get("AETHERIS_TEST_RG") or shutil.which("rg")
if rg:
    backends.append(("ripgrep", lambda: rg))
else:
    print("  [skip] ripgrep is not installed; only the fallback is checked")

results = {}
real = tools._ripgrep
try:
    for label, which in backends:
        tools._ripgrep = which
        print(f"\n--- {label} ---")
        found = tools.handle_search_in_file("find_me")
        results[label] = found
        check("the project's files are searched", "src/app.py:3:" in found
              and "src/util.ts:1:" in found and "docs/notes.md:3:" in found, found)
        check("an untracked file that is not ignored is too", "untracked_new.py:1:" in found)
        check("what .gitignore excludes is not", "dist/" not in found and "debug.log" not in found)
        check("and neither is a binary", "blob.bin" not in found)

        found = tools.handle_search_in_file("find_me", glob="*.py")
        check("a glob narrows it to matching file names", "src/app.py" in found
              and "util.ts" not in found and "notes.md" not in found, found)
        found = tools.handle_search_in_file("find_me", glob="src/*")
        check("or to a path", "src/app.py" in found and "src/util.ts" in found
              and "notes.md" not in found and "untracked_new" not in found, found)

        found = tools.handle_search_in_file("find_me", glob="docs/*", context=2)
        check("context shows the lines around a match",
              "docs/notes.md-1- line 1" in found and "docs/notes.md:3: find_me in prose" in found
              and "docs/notes.md-5- line 5" in found, found)
        found = tools.handle_search_in_file("find_me", glob="*.py", context=3)
        check("two matches in one stretch are one block, each counted once",
              found.count("src/app.py:3:") == 1 and found.count("src/app.py:7:") == 1
              and "Found 3 match" in found, found)

        found = tools.handle_search_in_file(r"def \w+_me", is_regex=True)
        check("a regex", "src/app.py:3:" in found and "util.ts" not in found, found)
        check("no match says so", "No matches" in tools.handle_search_in_file("zzz_nothing"))
finally:
    tools._ripgrep = real

if len(results) == 2:
    check("ripgrep and the fallback agree", results["python"] == results["ripgrep"],
          f"\n{results['python']}\n---\n{results['ripgrep']}")

print("\n--- limits ---")
tools._ripgrep = lambda: ""
check("a broken regex is an error, not a crash",
      tools.handle_search_in_file("(", is_regex=True).startswith("[Error]"))
check("context is a number", tools.handle_search_in_file("x", context="lots")
      .startswith("[Error]"))
write(root, "src/many.py", "hit\n" * 150)
found = tools.handle_search_in_file("hit", glob="many.py")
check("a hundred matches, then it says there are more", found.count("src/many.py:") == 100
      and "narrow it" in found, found[:120])
tools._ripgrep = real

plain = tempfile.mkdtemp(prefix="search-plain-")
os.chdir(plain)
write(plain, "main.c", "int find_me;\n")
write(plain, "build/out.c", "int find_me;\n")
write(plain, "node_modules/x/index.js", "find_me\n")
tools._ripgrep = lambda: ""
found = tools.handle_search_in_file("find_me")
tools._ripgrep = real
check("outside git, build and vendored directories are skipped by name",
      "main.c" in found and "build/" not in found and "node_modules" not in found, found)

print("\n--- find_files ---")
os.chdir(root)
write(root, "src/deep/er/conftest.py", "")
write(root, "conftest.py", "")
found = tools.handle_find_files("*.py")
check("a name pattern finds files at any depth", "src/app.py" in found
      and "src/deep/er/conftest.py" in found and "untracked_new.py" in found, found)
check("but not what .gitignore excludes", "dist/" not in found
      and "debug.log" not in tools.handle_find_files("*.log"))
found = tools.handle_find_files("conftest.py")
check("a plain name is found wherever it is",
      "conftest.py" in found.splitlines() and "src/deep/er/conftest.py" in found, found)
found = tools.handle_find_files("**/conftest.py")
check("**/ includes the top level",
      [l for l in found.splitlines()[1:]] == ["conftest.py", "src/deep/er/conftest.py"], found)
found = tools.handle_find_files("src/*.ts")
check("a pattern with a / matches the path", found.strip().endswith("src/util.ts")
      and "app.py" not in found, found)
check("nothing found says how patterns work", "matches file names" in
      tools.handle_find_files("*.nothing"))
check("no pattern is an error", tools.handle_find_files("").startswith("[Error]"))
for index in range(230):
    write(root, f"gen/f{index:03}.txt", "")
found = tools.handle_find_files("gen/*.txt")
check("at most 200, and it says how many there were",
      len([l for l in found.splitlines() if l.startswith("gen/")]) == 200
      and "230 files" in found, found.splitlines()[0])

print("\n--- read_file on a missing file names the same name elsewhere ---")
missed = tools.handle_read_file(os.path.join(root, "src", "conftest.py"))
check("a guessed path is pointed at where the name really is",
      "Cannot read file" in missed and "src/deep/er/conftest.py" in missed
      and "find_files" in missed, missed)
missed = tools.handle_read_file(os.path.join(root, "nowhere.cfg"))
check("and a name that is nowhere gets no hint", "Cannot read file" in missed
      and "find_files" not in missed, missed)

print("\n--- a symlink out of the project is not searched ---")
outside = tempfile.mkdtemp(prefix="search-outside-")
write(outside, "secret.txt", "OUTSIDE-SECRET-LINE\n")
linked = os.path.join(root, "linked_notes.md")
try:
    os.symlink(os.path.join(outside, "secret.txt"), linked)
    can_link = True
except (OSError, NotImplementedError):
    can_link = False            # Windows without the privilege
if can_link:
    write(root, "inside.md", "INSIDE-LINE\n")
    os.symlink(os.path.join(root, "inside.md"), os.path.join(root, "alias.md"))
    for label, which in backends:
        tools._ripgrep = which
        found = tools.handle_search_in_file("OUTSIDE-SECRET")
        check(f"{label}: a link that leads outside is not read", "OUTSIDE-SECRET" not in found
              or "No matches" in found, found)
    tools._ripgrep = real
    check("nor listed", "linked_notes.md" not in tools.handle_find_files("*.md"))
    check("a link that stays inside still is", "alias.md" in tools.handle_find_files("*.md"))
    os.remove(linked)
shutil.rmtree(outside, ignore_errors=True)

os.chdir(here)
shutil.rmtree(root, ignore_errors=True)
shutil.rmtree(plain, ignore_errors=True)

print("\n--- both engines see the same files, dot folders among them ---")
from aetheris import git_ops, permissions     # noqa: E402
engines = [("built in", lambda: "")] + ([("ripgrep", real)] if real() else [])
in_git = tempfile.mkdtemp(prefix="search-dots-")
git_ops._repo_root_cache.clear()
no_git = tempfile.mkdtemp(prefix="search-dots-plain-")
for root in (in_git, no_git):
    write(root, "ci.txt", "needle in the open\n")
    write(root, ".github/workflows/ci.yml", "needle in a workflow\n")
    write(root, ".eslintrc", "needle in a dotfile\n")
    write(root, ".git/needle.txt" if root == in_git else ".cache/needle.txt", "needle nobody wants\n")
    write(root, "node_modules/x/a.js", "needle in a dependency\n")
write(in_git, ".gitignore", "node_modules/\n")
subprocess.run(["git", "init", "-q"], cwd=in_git)
try:
    for name, which in engines:
        tools._ripgrep = which
        os.chdir(in_git)
        found = tools.handle_search_in_file("needle")
        check(f"{name}: a dot folder git does not ignore is searched",
              "ci.yml" in found and ".eslintrc" in found and "ci.txt" in found, found)
        check(f"{name}: git's own folder is not, nor what it ignores",
              "nobody wants" not in found and "dependency" not in found, found)
        os.chdir(no_git)
        found = tools.handle_search_in_file("needle")
        check(f"{name}: without git, dot folders and dependencies are left out, dotfiles are not",
              ".eslintrc" in found and "nobody wants" not in found and "ci.yml" not in found
              and "dependency" not in found, found)

    print("\n--- what a deny rule keeps from being read is not found by searching ---")
    os.chdir(in_git)
    write(in_git, "private/pay.py", "SALARY = 9000  # needle\ndef pay_kim():\n    pass\n")
    subprocess.run(["git", "add", "-A"], cwd=in_git)
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "x"], cwd=in_git)
    write(in_git, "private/pay.py", "SALARY = 9999  # needle\ndef pay_kim():\n    pass\n")
    write(in_git, "ci.txt", "needle, still in the open\n")
    for rule in ("Read(private/**)", "read_file(private/*)"):
        permissions.hold("deny", [rule], "test")
        for name, which in engines:
            tools._ripgrep = which
            found = tools.handle_search_in_file("needle")
            check(f"{name}, {rule}: its lines are not shown, the others are",
                  "SALARY" not in found and "ci.txt" in found, found)
            check("and that something was left out is said", "deny rule" in found, found)
        check(f"{rule}: nor in the diff", "9999" not in tools.handle_git_diff()
              and "still in the open" in tools.handle_git_diff(), tools.handle_git_diff())
        if config.TREE_SITTER_AVAILABLE:
            check(f"{rule}: nor by symbol", "private" not in tools.handle_find_symbol("pay_kim"),
                  tools.handle_find_symbol("pay_kim"))
        permissions.release("test")
    check("with no such rule nothing is said", "deny rule" not in tools.handle_search_in_file("needle"))
finally:
    tools._ripgrep = real
    permissions.release("test")

print("\n--- a page that sends the search somewhere private ---")
import http.server                      # noqa: E402
import threading                        # noqa: E402
from aetheris import netguard, websearch      # noqa: E402
reached = []


class Site(http.server.BaseHTTPRequestHandler):
    def log_message(self, *arguments):
        pass

    def do_GET(self):
        reached.append(self.path)
        self.send_response(302 if self.path in ("/public", "/moved", "/korean") else 200)
        if self.path == "/korean":      # as many a server sends it: UTF-8, not escaped
            self.send_header("Location", "/글".encode("utf-8").decode("latin-1"))
        if self.path == "/public":
            self.send_header("Location", "/private")
        if self.path == "/moved":
            self.send_header("Location", "/article")
        self.end_headers()
        if self.path not in ("/public", "/moved", "/korean"):
            self.wfile.write(b"the text of the page")


site = http.server.HTTPServer(("127.0.0.1", 0), Site)
threading.Thread(target=site.serve_forever, daemon=True).start()
real_refusal = netguard.refusal
netguard.refusal = lambda url, resolve=None: "private" if url.endswith("/private") else ""
try:
    base = f"http://127.0.0.1:{site.server_port}"
    page = websearch._fetch({"url": base + "/public", "text": "", "title": "", "snippet": "", "source": "x"})
    check("the private address is never asked for anything", reached == ["/public"], str(reached))
    check("and nothing is taken from it", page["text"] == "")
    page = websearch._fetch({"url": base + "/moved", "text": "", "title": "", "snippet": "", "source": "x"})
    check("an ordinary redirect is still followed", page["text"] == "the text of the page", page["text"])
    websearch._fetch({"url": base + "/korean", "text": "", "title": "", "snippet": "", "source": "x"})
    check("one to an address that is not ASCII too", reached[-1] == "/%EA%B8%80", reached[-1])
finally:
    netguard.refusal = real_refusal
    site.shutdown()

print("\n--- call_api sends the body it was given ---")
bodies = []


class Api(http.server.BaseHTTPRequestHandler):
    def log_message(self, *arguments):
        pass

    def do_POST(self):
        bodies.append((self.rfile.read(int(self.headers.get("Content-Length") or 0)).decode("utf-8"),
                       self.headers.get("Content-Type")))
        self.send_response(200)
        self.end_headers()


import json                             # noqa: E402
api = http.server.HTTPServer(("127.0.0.1", 0), Api)
threading.Thread(target=api.serve_forever, daemon=True).start()
for payload, wanted in (('{"a": 1}', {"a": 1}), ('[{"id": 1}, {"id": 2}]', [{"id": 1}, {"id": 2}]),
                        ([{"id": 1}], [{"id": 1}]), ("123", 123), ("false", False), ('"a word"', "a word"), ("null", None),
                        ([], []), ({}, {})):
    tools._send_api_call(f"http://127.0.0.1:{api.server_port}/", "POST", "", payload)
    body, kind = bodies.pop()
    check(f"{payload!r} arrives as JSON", bool(body) and json.loads(body) == wanted
          and "json" in (kind or ""), f"{body!r} {kind}")
tools._send_api_call(f"http://127.0.0.1:{api.server_port}/", "POST", "", "a=1&b=한글")
check("text that is not JSON arrives as it is", bodies.pop()[0] == "a=1&b=한글")
tools._send_api_call(f"http://127.0.0.1:{api.server_port}/", "POST", "", "")
check("and no payload is no body", bodies.pop()[0] == "")
api.shutdown()
os.chdir(tempfile.gettempdir())

print()
if failures:
    print(f"{len(failures)} FAILURE(S): {failures}")
    sys.exit(1)
print("search checks passed")
