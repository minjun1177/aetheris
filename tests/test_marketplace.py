"""Marketplaces, the plugin directory, and manifest component paths.

Offline: marketplaces and plugins are git repositories made here and fetched
over file://, and the directory API is a fake `requests.get`. HOME and
AETHERIS_HOME are temp dirs, so the developer's real ~/.claude is never read.
"""
import atexit
import contextlib
import io
import json
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile
tempfile.tempdir = tempfile.mkdtemp(prefix="market-run-")
atexit.register(shutil.rmtree, tempfile.tempdir, ignore_errors=True)

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
HOME = tempfile.mkdtemp(prefix="market-home-")
os.environ["AETHERIS_HOME"] = HOME
os.environ["HOME"] = os.environ["USERPROFILE"] = HOME
for variable in ("GIT_AUTHOR_NAME", "GIT_COMMITTER_NAME"):
    os.environ[variable] = "test"
for variable in ("GIT_AUTHOR_EMAIL", "GIT_COMMITTER_EMAIL"):
    os.environ[variable] = "test@example.com"
from aetheris import config
config.SAVE_CHAT_HISTORY = False
config.MCP_ENABLED = False
config.CHANNEL_ENABLED = False
config.CLAUDE_COMPAT = True

from aetheris import agents, app, commands, marketplace, mcp_client, plugins, skills, tools, trust, tui  # noqa: E402
from aetheris.marketplace import MarketError  # noqa: E402

failures = []


def check(label, ok, extra=""):
    if not ok:
        failures.append(label)
    print(f"  [{'ok  ' if ok else 'FAIL'}] {label}{f'  {extra}' if extra else ''}")


def write(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as handle:
        handle.write(text if isinstance(text, str) else json.dumps(text))
    return path


def uri(path):
    return pathlib.Path(path).as_uri()


def git(folder, *arguments):
    return subprocess.run(["git", *arguments], cwd=folder, check=True, capture_output=True,
                          text=True).stdout.strip()


def commit(folder):
    git(folder, "add", "-A")
    git(folder, "commit", "-q", "-m", "change")
    return git(folder, "rev-parse", "HEAD")


def repo(folder):
    os.makedirs(folder, exist_ok=True)
    git(folder, "init", "-q", "-b", "main")
    return folder


def fails(function, *args, contains=""):
    try:
        function(*args)
    except MarketError as error:
        return contains.lower() in str(error).lower()
    return False


def quiet(function, *args):
    with contextlib.redirect_stdout(io.StringIO()) as out:
        result = function(*args)
    return result, out.getvalue()


WORK = tempfile.mkdtemp(prefix="market-work-")
os.chdir(tempfile.mkdtemp(prefix="market-project-"))

print("parse_source")
check("owner/repo is github", marketplace.parse_source("acme/tools") ==
      {"source": "github", "repo": "acme/tools"})
check("owner/repo@ref keeps the ref", marketplace.parse_source("acme/tools@v2")["ref"] == "v2")
check("a .git URL is git, #ref kept", marketplace.parse_source("https://h.example/x.git#dev") ==
      {"source": "git", "url": "https://h.example/x.git", "ref": "dev"})
check("a github page URL is git",
      marketplace.parse_source("https://github.com/acme/tools")["source"] == "git")
check("another https URL is a marketplace.json",
      marketplace.parse_source("https://h.example/m.json")["source"] == "url")
check("a folder is a directory", marketplace.parse_source(WORK)["source"] == "directory")
check("nonsense is refused", fails(marketplace.parse_source, "not a source at all"))

# ---------------------------------------------------------------------------
# a plugin in its own repository, fetched by sha (git-subdir) and whole (url)
# ---------------------------------------------------------------------------
REMOTE = repo(os.path.join(WORK, "remote"))
write(os.path.join(REMOTE, "plugins", "far", ".claude-plugin", "plugin.json"),
      {"name": "far", "description": "far away"})
write(os.path.join(REMOTE, "plugins", "far", "skills", "far-skill", "SKILL.md"),
      "---\nname: far-skill\ndescription: from far\n---\nbody\n")
write(os.path.join(REMOTE, "plugins", "far", "solo", "SKILL.md"),
      "---\nname: solo\ndescription: one skill folder\n---\nsolo body\n")
write(os.path.join(REMOTE, "elsewhere", "secret.txt"), "not part of far\n")
FIRST = commit(REMOTE)
WHOLE = repo(os.path.join(WORK, "whole"))
write(os.path.join(WHOLE, ".claude-plugin", "plugin.json"), {"name": "whole", "version": "2.0.0"})
write(os.path.join(WHOLE, "commands", "hello.md"), "---\ndescription: hi\n---\nsay hi\n")
write(os.path.join(WHOLE, "extra", "only.md"), "---\ndescription: only\n---\njust this\n")
write(os.path.join(WHOLE, "agents", "a.md"), "---\nname: whole-a\ndescription: a\n---\nbe a\n")
write(os.path.join(WHOLE, "agents", "b.md"), "---\nname: whole-b\ndescription: b\n---\nbe b\n")
commit(WHOLE)
# A link out of the plugin must not come along into the cache. Windows may not
# let this account make one; the check is then skipped.
try:
    os.symlink(os.path.join(WORK, "remote", "elsewhere", "secret.txt"),
               os.path.join(WHOLE, "leak.txt"))
    LINKS = True
except (OSError, NotImplementedError):
    LINKS = False
LINKED = commit(WHOLE)

# ---------------------------------------------------------------------------
# the marketplace: a git repository with relative and remote plugins
# ---------------------------------------------------------------------------
MARKET = repo(os.path.join(WORK, "market"))
write(os.path.join(MARKET, "plugins", "near", ".claude-plugin", "plugin.json"),
      {"name": "near", "version": "1.0.0"})
write(os.path.join(MARKET, "plugins", "near", "skills", "near-skill", "SKILL.md"),
      "---\nname: near-skill\ndescription: from near\n---\nbody\n")
write(os.path.join(MARKET, "plugins", "impostor", ".claude-plugin", "plugin.json"),
      {"name": "someone-else"})


def catalog(far_sha, whole_sha=None):
    return {"name": "acme", "owner": {"name": "Acme"}, "renames": {"old-near": "near"},
            "plugins": [
                {"name": "near", "description": "a near one", "source": "./plugins/near"},
                {"name": "far", "description": "from another repo", "category": "dev",
                 "source": {"source": "git-subdir", "url": uri(REMOTE),
                            "path": "plugins/far", "ref": "main", "sha": far_sha},
                 "skills": ["./solo"]},
                {"name": "whole", "source": {"source": "url", "url": uri(WHOLE),
                                             "sha": whole_sha or LINKED},
                 "commands": ["./extra/only.md"]},
                {"name": "runner", "source": {"source": "command", "command": "make-plugin"}},
                {"name": "npmish", "source": {"source": "npm", "package": "x"}},
                {"name": "sneaky", "source": "./../market"},
                {"name": "impostor", "source": "./plugins/impostor"},
                {"name": "../evil", "source": "./plugins/near"},
            ]}


write(os.path.join(MARKET, ".claude-plugin", "marketplace.json"), catalog(FIRST))
commit(MARKET)

print("marketplace add")
shutil.copytree(os.path.join(MARKET, ".git"), f"{MARKET}.git")     # a bare-looking address
git(f"{MARKET}.git", "config", "core.bare", "true")
check("added from a git URL", marketplace.add_marketplace(uri(f"{MARKET}.git")) == "acme")
check("kept under the aetheris home",
      marketplace.known()["acme"]["installLocation"].startswith(os.path.realpath(HOME))
      or marketplace.known()["acme"]["installLocation"].startswith(HOME))
check("listed as aetheris's", marketplace.known()["acme"]["owner"] == "aetheris")
check("the same name twice is refused",
      fails(marketplace.add_marketplace, uri(f"{MARKET}.git"), contains="already added"))
OFFICIAL = os.path.join(WORK, "official")
write(os.path.join(OFFICIAL, ".claude-plugin", "marketplace.json"),
      {"name": "claude-plugins-official", "owner": {"name": "x"}, "plugins": []})
check("a reserved name from elsewhere is refused",
      fails(marketplace.add_marketplace, OFFICIAL, contains="anthropic"))
BAD = os.path.join(WORK, "bad")
write(os.path.join(BAD, ".claude-plugin", "marketplace.json"),
      {"name": "../up", "owner": {"name": "x"}, "plugins": []})
check("a name that is a path is refused", fails(marketplace.add_marketplace, BAD))
NOOWNER = os.path.join(WORK, "noowner")
write(os.path.join(NOOWNER, ".claude-plugin", "marketplace.json"), {"name": "n", "plugins": []})
check("a marketplace with no owner is refused",
      fails(marketplace.add_marketplace, NOOWNER, contains="owner"))

print("search and entries")
names = [item["name"] for _, item in marketplace.search("")]
check("search lists the valid names", "near" in names and "far" in names and "../evil" not in names)
check("search matches words in the description",
      [item["name"] for _, item in marketplace.search("another repo")] == ["far"])
check("a renamed plugin is found under its old name",
      marketplace.entry("old-near", "acme").get("name") == "near")

print("install refusals")
check("a command source is refused", fails(marketplace.install, "runner", "acme",
                                           contains="running a program"))
check("an npm source is refused", fails(marketplace.install, "npmish", "acme", contains="npm"))
check("a path out of the marketplace is refused", fails(marketplace.install, "sneaky", "acme"))
check("plugin.json under another name is refused",
      fails(marketplace.install, "impostor", "acme", contains="someone-else"))
check("an unknown plugin is refused", fails(marketplace.install, "nobody", "acme"))
check("an unknown marketplace is refused", fails(marketplace.install, "near", "nowhere"))
check("nothing was recorded for them", marketplace.installed() == {})

print("install")
near = marketplace.install("near", "acme")
check("relative plugin copied into the cache", os.path.isfile(os.path.join(
    near["installPath"], ".claude-plugin", "plugin.json")) and "cache" in near["installPath"])
check("its plugin.json version is used", near["version"] == "1.0.0")
far = marketplace.install("far", "acme")
check("git-subdir pinned to the sha", far["gitCommitSha"] == FIRST)
check("no version anywhere: the sha's first 12", far["version"] == FIRST[:12])
check("only the plugin's folder is kept",
      not os.path.exists(os.path.join(far["installPath"], "elsewhere"))
      and os.path.isdir(os.path.join(far["installPath"], "skills")))
check("no .git in the cache", not os.path.exists(os.path.join(far["installPath"], ".git")))
whole = marketplace.install("whole", "acme")
check("url source installed", whole["version"] == "2.0.0")
check("a link leading out of the plugin was dropped", not LINKS or
      not os.path.lexists(os.path.join(whole["installPath"], "leak.txt")))
check("three recorded", sorted(marketplace.installed()) == ["far@acme", "near@acme", "whole@acme"])

print("discovered and trusted")
found = {p.name: p for p in plugins.discover() if p.source == "market"}
check("installed plugins are discovered", sorted(found) == ["far", "near", "whole"])
check("nothing runs before trust", plugins.active() == [])
for plugin in found.values():
    trust.remember_plugin(plugin.key, True)
active = {p.name: p for p in plugins.active()}
check("all three active after trust", sorted(active) == ["far", "near", "whole"])
skill_names = skills.discover_skills(force=True)
check("default skills/ still read", "far-skill" in skill_names and "near-skill" in skill_names)
check("the entry's skills path adds one skill folder (strict merge)", "solo" in skill_names)
cmds, _ = commands.discover(tui.reserved_names())
check("an entry commands path replaces commands/",
      "only" in cmds and "hello" not in cmds, str(sorted(cmds)))
check("its plugin.json was not the manifest file", active["whole"].manifest_file == "")

print("manifest component rules")
LOCAL = os.path.join(WORK, "local-plugin")
write(os.path.join(LOCAL, ".claude-plugin", "plugin.json"), {
    "name": "local", "agents": ["./agents/one.md", "./agents", "../x.md", "agents/two.md"],
    "commands": {"about": {"content": "hi"}}, "skills": ["./missing"]})
write(os.path.join(LOCAL, "agents", "one.md"), "---\nname: local-one\ndescription: one\n---\nx\n")
write(os.path.join(LOCAL, "agents", "two.md"), "---\nname: local-two\ndescription: two\n---\ny\n")
write(os.path.join(LOCAL, "commands", "default.md"), "default command\n")
quiet(app._plugin_command, f"add {LOCAL}")
local = [p for p in plugins.discover() if p.name == "local"][0]
trust.remember_plugin(local.key, True)
named = agents.discover()[0]
check("an agents path names one file; agents/ is not read",
      "local-one" in named and "local-two" not in named, str(sorted(named)))
notes = plugins.unsupported(local)
check("a folder, a path out of the plugin and one without ./ are reported",
      any("./agents (" in n for n in notes) and any("../x.md" in n for n in notes)
      and any("agents/two.md" in n for n in notes), str(notes))
check("a commands table is reported, and replaces commands/",
      any("commands table" in n for n in notes)
      and "default" not in commands.discover(tui.reserved_names())[0])
check("a missing skills path is reported", any("./missing" in n for n in notes))
STRICT = os.path.join(WORK, "strict")
write(os.path.join(STRICT, ".claude-plugin", "plugin.json"), {"name": "strict", "skills": ["./a"]})
conflict = plugins._build("strict", STRICT, "market", True, "", "strict@x",
                          {"name": "strict", "strict": False, "skills": ["./b"]})
check("strict: false with components in both is a problem", "refuses" in conflict.problem)
merged = plugins._build("strict", STRICT, "market", True, "", "strict@x",
                        {"name": "strict", "skills": ["./b"]})
check("strict (default) appends the entry's components", merged.manifest["skills"] == ["./a", "./b"])
bare = plugins._build("strict", os.path.join(WORK, "remote", "plugins", "far", "solo"),
                      "market", True, "", "solo@x", {"name": "solo", "version": "9"})
check("no plugin.json: the entry is the manifest", bare.version == "9")

print("update")
write(os.path.join(REMOTE, "plugins", "far", "skills", "far-skill", "SKILL.md"),
      "---\nname: far-skill\ndescription: from far, new\n---\nbody 2\n")
SECOND = commit(REMOTE)
check("same pinned sha: up to date", "up to date" in marketplace.update("far@acme"))
write(os.path.join(MARKET, ".claude-plugin", "marketplace.json"), catalog(SECOND))
commit(MARKET)
marketplace._remove(f"{MARKET}.git")    # git objects are read-only: plain rmtree fails on Windows
shutil.copytree(os.path.join(MARKET, ".git"), f"{MARKET}.git")
git(f"{MARKET}.git", "config", "core.bare", "true")
check("marketplace updated", marketplace.update_marketplace("acme") == "acme updated")
old_path = marketplace.installed()["far@acme"]["installPath"]
message = marketplace.update("far@acme")
check("a new sha installs the new version", SECOND[:12] in message, message)
check("the old version's folder is gone", not os.path.exists(old_path))
check("the new one is in place", "body 2" in open(os.path.join(
    marketplace.installed()["far@acme"]["installPath"], "skills", "far-skill", "SKILL.md")).read())
check("a new version is asked about again",
      plugins.state([p for p in plugins.discover() if p.name == "far"][0]) == "untrusted")

# A newer commit under the same version: Claude Code keeps the copy it has,
# and so must this - replacing it would run new code under the old "yes".
whole_before = marketplace.installed()["whole@acme"]
write(os.path.join(WHOLE, "extra", "only.md"), "---\ndescription: only\n---\nchanged code\n")
os.remove(os.path.join(WHOLE, "leak.txt")) if LINKS else None
WHOLE_NEW = commit(WHOLE)
write(os.path.join(MARKET, ".claude-plugin", "marketplace.json"), catalog(SECOND, WHOLE_NEW))
commit(MARKET)
marketplace._remove(f"{MARKET}.git")    # git objects are read-only: plain rmtree fails on Windows
shutil.copytree(os.path.join(MARKET, ".git"), f"{MARKET}.git")
git(f"{MARKET}.git", "config", "core.bare", "true")
marketplace.update_marketplace("acme")
message = marketplace.update("whole@acme")
check("same version, newer commit: up to date, and it says why",
      "up to date" in message and "until the version changes" in message, message)
check("and the copy here is the one that was trusted",
      "just this" in open(os.path.join(whole_before["installPath"], "extra", "only.md")).read()
      and marketplace.installed()["whole@acme"]["gitCommitSha"] == whole_before["gitCommitSha"])
_, out = quiet(app._plugin_command, "install whole@acme")
check("installing it again says it is already there", "already installed" in out, out[-200:])

print("names and deletes")
check("Windows device names are not names",
      not any(marketplace.valid_name(n) for n in ("con", "NUL", "aux.json", "com1", "lpt9")))
check("nor is one ending in a dot", not marketplace.valid_name("plugin."))
check("an ordinary name is", marketplace.valid_name("console") and marketplace.valid_name("a.b"))
cache_root = marketplace._root("cache")
check("the cache itself is not one of its entries to delete",
      not marketplace._below(cache_root, cache_root)
      and marketplace._below(os.path.join(cache_root, "x"), cache_root))
check("a ref that is an option is refused", fails(marketplace._checkout, uri(REMOTE), "--upload-pack=x",
                                                 "", "", os.path.join(WORK, "never")))
if LINKS:
    CHECKOUT = os.path.join(WORK, "checkout")
    os.makedirs(CHECKOUT)
    os.symlink(WORK, os.path.join(CHECKOUT, "out"))
    check("a plugin path that is a link out of the checkout is refused",
          fails(marketplace._subfolder, CHECKOUT, "out", "x", contains="leads out"))

print("uninstall and marketplace remove")
path = marketplace.installed()["near@acme"]["installPath"]
near_key = [p for p in plugins.discover() if p.name == "near"][0].key
check("uninstall", marketplace.uninstall("near@acme") and not os.path.exists(path))
check("and its answer goes with it", trust.plugin_decision(near_key) is None)
check("uninstall of nothing is False", marketplace.uninstall("near@acme") is False)
trust.remember_plugin(near_key, True)       # a "yes" left behind, from whatever cause
marketplace.install("near", "acme")
check("the same version installed again is asked about again",
      trust.plugin_decision(near_key) is None
      and plugins.state([p for p in plugins.discover() if p.name == "near"][0]) == "untrusted")
marketplace.uninstall("near@acme")
marketplace._record("far@other", dict(marketplace.installed()["far@acme"],
                                      installPath=os.path.join(WORK, "far-other")))
shutil.copytree(marketplace.installed()["far@acme"]["installPath"], os.path.join(WORK, "far-other"))
_, out = quiet(app._plugin_command, "remove far")
check("one name in two marketplaces: remove asks which",
      "Name one" in out and "far@other" in out and "far@acme" in marketplace.installed(), out[-200:])
far_acme = [p for p in plugins.discover()
            if os.path.realpath(p.root) == os.path.realpath(marketplace.installed()["far@acme"]["installPath"])][0]
before = trust.plugin_decision(far_acme.key)
_, out = quiet(app._plugin_command, "disable far")
check("and so does disable", "Name one" in out and trust.plugin_decision(far_acme.key) == before, out[-200:])
trust.remember_plugin(far_acme.key, True)
_, out = quiet(app._plugin_command, "disable far@acme")
check("name@market names one", trust.plugin_decision(far_acme.key) is False, out[-200:])
far_both = [p for p in plugins.discover() if p.name == "far"]
for plugin in far_both:
    trust.remember_plugin(plugin.key, True)
real_menu = app._menu
app._menu = lambda question, labels: labels.index("Turn off")
for label, _, act in app._installed_rows():
    if label.startswith("far "):
        quiet(act)
app._menu = real_menu
check("the Installed tab turns off the plugin of its row, though the name is shared",
      len(far_both) == 2 and all(trust.plugin_decision(p.key) is False for p in far_both),
      str([trust.plugin_decision(p.key) for p in far_both]))
real_forget = trust.forget_plugins
trust.forget_plugins = lambda keys: "trusted-configs.json could not be written (test)"
check("an answer that cannot be forgotten stops the uninstall",
      fails(marketplace.uninstall, "far@acme", contains="would still apply")
      and "far@acme" in marketplace.installed())
real_remember = trust.remember_plugin
trust.remember_plugin = lambda key, trusted: "trusted-configs.json could not be written (test)"
_, out = quiet(app._plugin_command, "enable far@acme")
trust.remember_plugin = real_remember
check("a switch that cannot be saved says so, not ✓",
      "still off" in out and "✓" not in out and trust.plugin_decision(far_acme.key) is False, out[-200:])
far_path = os.path.normcase(os.path.realpath(marketplace.installed()["far@acme"]["installPath"]))
trust.forget_plugins = lambda keys: ("trusted-configs.json could not be written (test)"
                                     if any(k.endswith("@" + far_path) for k in keys) else real_forget(keys))
message = fails(marketplace.remove_marketplace, "acme", contains="acme is kept")
check("a plugin that cannot be uninstalled keeps the marketplace, and says what went",
      message and "acme" in marketplace.known() and "far@acme" in marketplace.installed()
      and "whole@acme" not in marketplace.installed())
trust.forget_plugins = real_forget
marketplace._record("far@other", None)
removed = marketplace.remove_marketplace("acme")
check("removing it again finishes the job",
      removed == ["far@acme"] and marketplace.installed() == {})
check("and forgets it", "acme" not in marketplace.known())

print("local folder marketplace: plugins used in place")
LOCALMARKET = os.path.join(WORK, "localmarket")
write(os.path.join(LOCALMARKET, ".claude-plugin", "marketplace.json"),
      {"name": "mine", "owner": {"name": "me"}, "metadata": {"pluginRoot": "./plugins"},
       "plugins": [{"name": "dev", "source": "dev"}]})
write(os.path.join(LOCALMARKET, "plugins", "dev", ".claude-plugin", "plugin.json"), {"name": "dev"})
check("added from a folder", marketplace.add_marketplace(LOCALMARKET) == "mine")
dev = marketplace.install("dev", "mine")
check("a bare name resolves under pluginRoot, and is used in place",
      dev["installPath"] == os.path.realpath(os.path.join(LOCALMARKET, "plugins", "dev")))
check("removing a folder marketplace leaves the folder",
      marketplace.remove_marketplace("mine") == ["dev@mine"] and os.path.isdir(LOCALMARKET))

print("the plugin state files are not the model's to write")
for target in (marketplace.installed_file(), marketplace.known_file(), marketplace.consent_file()):
    check(f"{os.path.basename(target)} is refused to tools",
          tools._writes_harness_control("write_file", {"filepath": target})[0] != "")

print("the directory")
DIRREPO = repo(os.path.join(WORK, "dirrepo"))
write(os.path.join(DIRREPO, "pack", ".claude-plugin", "plugin.json"), {"name": "packed"})
write(os.path.join(DIRREPO, "pack", "skills", "p", "SKILL.md"),
      "---\nname: packed-skill\ndescription: p\n---\nx\n")
DIRSHA = commit(DIRREPO)
LISTINGS = [
    {"id": "plugin_1", "name": "Packed", "slug": "acme/packed", "summary": "a packed plugin",
     "verified_tier": "community", "checks": {"review": {"state": "none"}},
     "source": {"type": "directory", "repository": {
         "url": uri(DIRREPO), "path": "pack", "reviewed_commit": DIRSHA}}},
    {"id": "plugin_2", "name": "Remote Thing", "slug": "remote-thing", "verified_tier": "partner",
     "checks": {"review": {"state": "done"}}, "source": {"type": "directory"},
     "components": [{"type": "mcp_server", "name": "Remote Thing",
                     "endpoint": {"type": "fixed", "url": "https://mcp.example.com/mcp"}},
                    {"type": "mcp_server", "name": "Yours",
                     "endpoint": {"type": "user_provided"}}]},
]
asked = []


class FakeResponse:
    def __init__(self, data, status=200):
        self._data, self.status_code, self.ok = data, status, status < 400

    def json(self):
        return self._data


def fake_get(url, params=None, **_):
    asked.append((url, dict(params or {})))
    text = str((params or {}).get("q", "")).lower()
    return FakeResponse({"data": [item for item in LISTINGS
                                  if text in json.dumps(item).lower()], "next_page": None})


import requests  # noqa: E402
real_get, requests.get = requests.get, fake_get
check("off until answered", marketplace.directory_consent() is None
      and fails(marketplace.search_directory, "x", contains="directory on"))
check("not one request before the answer", asked == [])

prompts = []


def answer(reply):
    def ask(title, *args, **kwargs):
        prompts.append(title)
        return reply
    return ask


real_ask, tui.ask_the_driver = tui.ask_the_driver, answer("n")
_, out = quiet(app._plugin_command, "search packed")
check("the first search warns that the API is unofficial and asks",
      len(prompts) == 1 and "unofficial" in out.lower() and "any time" in out.lower())
check("a no is kept", marketplace.directory_consent() is False and asked == [])
quiet(app._plugin_command, "search packed")
check("and not asked again", len(prompts) == 1 and asked == [])
tui.ask_the_driver = answer("y")
_, out = quiet(app._plugin_command, "directory on")
check("/plugin directory on shows the warning and asks, then turns it on",
      marketplace.directory_consent() is True and len(prompts) == 2 and "any time" in out.lower())
os.remove(marketplace.consent_file())
tui.ask_the_driver = answer(None)
_, out = quiet(app._plugin_command, "search packed")
check("no answer keeps nothing: asked again next time",
      marketplace.directory_consent() is None and asked == [] and "No answer" in out)
tui.ask_the_driver = answer("y")
_, out = quiet(app._plugin_command, "search packed")
check("a yes is kept and the directory is searched",
      marketplace.directory_consent() is True and "acme/packed" in out, out[-300:])
check("the API is asked with q", asked and asked[-1] == (marketplace.DIRECTORY_URL,
                                                       {"q": "packed", "limit": 20}))
check("a listing is found by slug", marketplace.directory_listing("acme/packed")["id"] == "plugin_1")
check("and by exact name", marketplace.directory_listing("packed")["id"] == "plugin_1")
check("an unknown one is an error", fails(marketplace.directory_listing, "nothing-here"))

prompts.clear()
_, out = quiet(app._plugin_command, "install acme/packed")
record = marketplace.installed().get(f"packed@{marketplace.DIRECTORY}")
check("a repository listing installs at the reviewed commit, under its plugin.json name",
      record is not None and record["gitCommitSha"] == DIRSHA, out[-400:])
check("its tier and review are shown", "community, not reviewed" in out)
check("and the plugin is asked about", prompts == ["Use plugin packed?"], str(prompts))
check("the directory slug is kept for updates", record and record["directory"] == "acme/packed")
check("update at the same reviewed commit: up to date",
      "up to date" in marketplace.update(f"packed@{marketplace.DIRECTORY}"))

tui.ask_the_driver = answer("n")
prompts.clear()
_, out = quiet(app._plugin_command, "install remote-thing")
check("a connector shows its address and asks before it is added",
      prompts == ["Add Remote Thing's MCP server?"] and "mcp.example.com" in out
      and not os.path.exists(mcp_client.USER_CONFIG_FILE), str(prompts))
tui.ask_the_driver = answer("y")
_, out = quiet(app._plugin_command, "install remote-thing")
servers = json.load(open(mcp_client.USER_CONFIG_FILE))["mcpServers"]
check("a connector adds its fixed address as a remote MCP server",
      servers.get("remote-thing") == {"type": "http", "url": "https://mcp.example.com/mcp"},
      str(servers))
check("an address the person supplies is said, not guessed",
      "yours" not in servers and "supply" in out)

requests.get = lambda *a, **k: FakeResponse({"type": "error", "error": {"message": "gone"}}, 404)
check("an API that changed is a clear error",
      fails(marketplace.search_directory, "x", contains="not a documented api"))
requests.get, tui.ask_the_driver = real_get, real_ask

print("/plugin at a terminal: the tabs")
from aetheris import picker  # noqa: E402
marketplace.add_marketplace(LOCALMARKET)
os.remove(marketplace.consent_file())
if os.path.exists(marketplace.directory_cache_file()):
    os.remove(marketplace.directory_cache_file())
asked.clear()
requests.get = fake_get
prompts.clear()
tui.ask_the_driver = answer("y")
shown_tabs, script, menus = [], [], []


def fake_tabs(tabs, start=0, input=None, output=None, searches=None):
    shown_tabs.append((tabs, start, searches))
    step = script.pop(0)
    return step(tabs) if callable(step) else step


def fake_menu(question, labels, descriptions=None, **_):
    menus.append((question, list(labels)))
    return labels.index(menu_answers.pop(0))


def row(tabs, tab, text):
    return tab, next(i for i, o in enumerate(tabs[tab]["options"]) if text in o["label"])


real_tabs, real_browse = picker.browse_tabs, picker.browse
picker.browse_tabs, picker.browse = fake_tabs, fake_menu
menu_answers = ["Install", "Back", "Show its plugins"]
script = [lambda tabs: row(tabs, 0, "dev@mine"),
          lambda tabs: row(tabs, 1, "acme/packed"),
          lambda tabs: row(tabs, 3, "mine"),
          None]
_, out = quiet(app._plugin_browser)
picker.browse_tabs, picker.browse = real_tabs, real_browse
headers = [t["header"] for t in shown_tabs[0][0]]
check("five tabs, as Claude Code's: Discover, Directory, Installed, Marketplaces, Errors",
      [h.split(" (")[0] for h in headers] == ["Discover", "Directory", "Installed",
                                               "Marketplaces", "Errors"], str(headers))
check("an undecided directory is asked about before the first look",
      prompts and prompts[0] == "Use the unofficial plugin directory API?", str(prompts))
check("Enter on a Discover row offers Install, which installs and asks about the plugin",
      menus[0][1] == ["Install", "Back"] and "dev@mine" in marketplace.installed()
      and "Use plugin dev?" in prompts, str(menus))
second = shown_tabs[1][0]
check("the list comes back with it marked installed, and in Installed",
      any(o["label"] == "dev@mine  ✓ installed" for o in second[0]["options"])
      and any(o["label"].startswith("dev ") for o in second[2]["options"]))
check("the directory lists its plugins, with kind and who stands behind them",
      any("acme/packed" == o["label"] and "community, not reviewed" in o["description"]
          for o in second[1]["options"]))
check("a directory row offers Install or Back", menus[1] == (
    "acme/packed (from the unofficial directory)", ["Install", "Back"]), str(menus[1]))
check("a marketplace row shows its plugins: Discover, searched for it",
      shown_tabs[3][1] == 0 and shown_tabs[3][2] == {0: "@mine"}, str(shown_tabs[3][1:]))
check("the browser stays on the tab it was left on", shown_tabs[2][1] == 1)
listing_requests = [a for a in asked if a[1].get("limit") == 1000]
check("the whole directory was read once, a thousand at a time", len(listing_requests) == 1,
      str(asked))
marketplace.directory_all()
check("and is kept: the next look reads no more", len([a for a in asked
                                                        if a[1].get("limit") == 1000]) == 1)
marketplace.directory_all(refresh=True)
check("until it is a day old (or asked to)", len([a for a in asked
                                                   if a[1].get("limit") == 1000]) == 2)
requests.get = lambda *a, **k: FakeResponse({"error": {"message": "gone"}}, 500)
listings, note = marketplace.directory_all(refresh=True)
check("an API that fails falls back to the kept copy, and says so",
      len(listings) == len(LISTINGS) and "copy from" in note, note)
cache = json.load(open(marketplace.directory_cache_file()))
write(marketplace.directory_cache_file(), dict(cache, fetched="damaged"))
requests.get = fake_get
listings, note = marketplace.directory_all()
check("a damaged date in the cache reads the list again", len(listings) == len(LISTINGS), note)

print("/plugin: errors")
known = json.load(open(marketplace.known_file()))
known["broken"] = {"source": {"source": "directory", "path": os.path.join(WORK, "gone")},
                   "installLocation": os.path.join(WORK, "gone")}
write(marketplace.known_file(), known)
os.remove(marketplace.directory_cache_file())
requests.get = lambda *a, **k: FakeResponse({"error": {"message": "gone"}}, 500)
shown_tabs.clear()
menus.clear()
menu_answers = ["Try again"]


def then_fixed(tabs):
    requests.get = fake_get     # the API is back for the second look
    return row(tabs, 1, "Could not be read")


script = [then_fixed, None]
picker.browse_tabs, picker.browse = fake_tabs, fake_menu
_, out = quiet(app._plugin_browser)
picker.browse_tabs, picker.browse = real_tabs, real_browse
first, second = shown_tabs[0][0], shown_tabs[1][0]
check("a directory that cannot be read is marked on its tab, and is its first row",
      first[1]["header"] == "Directory (0 !)"
      and first[1]["options"][0]["label"] == "✗ Could not be read"
      and "not a documented API" in first[1]["options"][0]["description"], first[1]["header"])
errors = {o["label"]: o["description"] for o in first[4]["options"]}
check("Errors lists the directory, a marketplace that cannot be read, and a plugin's "
      "unused manifest entries",
      "✗ plugin directory" in errors and "✗ marketplace broken" in errors
      and "✗ local" in errors and first[4]["header"] == f"Errors ({len(first[4]['options'])})",
      str(errors))
check("Enter on the directory's error offers to try again, and does",
      menus and menus[0][1] == ["Try again", "Back"]
      and second[1]["header"] == f"Directory ({len(LISTINGS)})", second[1]["header"])
check("and its Errors row is gone once it reads",
      not any(o["label"] == "✗ plugin directory" for o in second[4]["options"]))
requests.get, tui.ask_the_driver = real_get, real_ask

print()
if failures:
    print(f"{len(failures)} FAILED: {failures}")
    sys.exit(1)
print("all passed")
