"""The sandbox: model-run commands write only where they should, and never run bare.

Three things have to hold on every OS, and the platform tool cannot be assumed:

* what is built for the tool (bubblewrap's argv, macOS's SBPL profile, the
  Windows labels) is plain text and bookkeeping, so it is checked everywhere;
* with the tool present, a command really is confined - it writes in the
  project, cannot write elsewhere, cannot reach a local server (Linux and
  macOS), and a `sandbox: false` call asks even in auto mode;
* with the tool missing and `SANDBOX` on, the command is refused with an
  install hint and is never run unsandboxed.

The real runs happen where the tool exists; CI's macOS and Windows jobs run
them there.
"""
import atexit
import json
import os
import shutil
import socket
import sys
import tempfile
import threading
import time
tempfile.tempdir = tempfile.mkdtemp(prefix="sandbox-run-")  # every temp path below lands here
atexit.register(shutil.rmtree, tempfile.tempdir, ignore_errors=True)

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
HOME = tempfile.mkdtemp(prefix="sandbox-home-")
os.environ["AETHERIS_HOME"] = HOME
os.environ["HOME"] = HOME
os.environ["USERPROFILE"] = HOME
from aetheris import config
config.MCP_ENABLED = False
config.SAVE_CHAT_HISTORY = False
config.PERMISSIONS_ENABLED = False

failures = []


def check(label, ok, extra=""):
    if not ok:
        failures.append(label)
    print(f"  [{'ok  ' if ok else 'FAIL'}] {label}{f'  {extra}' if extra else ''}")


from aetheris import sandbox, shell_session, tools, toolspec, tui, doctor, background, vm, verify
from aetheris import winsandbox

WINDOWS = sys.platform == "win32"
PROJECT = os.path.realpath(tempfile.mkdtemp(prefix="sandbox-project-"))
os.chdir(PROJECT)

print("\n--- the settings exist and are off ---")
check("SANDBOX is off by default", config.SANDBOX is False)
check("SANDBOX_NETWORK is off by default (network blocked)", config.SANDBOX_NETWORK is False)
check("both are settable", {"SANDBOX", "SANDBOX_NETWORK"} <= set(config.settable()))

print("\n--- bubblewrap's argv ---")
argv = sandbox.linux_argv("echo hi", ["/work/p", "/work/q"], "/scratch/s", network=False)
check("starts with bwrap and a read-only root", argv[:4] == ["bwrap", "--ro-bind", "/", "/"], str(argv[:5]))
check("each writable dir is bound onto itself",
      all(argv[i:i + 3] in ([argv[i], d, d] for d in ["/work/p", "/work/q"])
          for i, a in enumerate(argv) if a == "--bind" and argv[i + 1] in ("/work/p", "/work/q"))
      and argv.count("--bind") == 3, str(argv))
check("the scratch dir is /tmp", ["--bind", "/scratch/s", "/tmp"] == argv[argv.index("/scratch/s") - 1:argv.index("/scratch/s") + 2])
check("/tmp is mounted before the project, so a project under /tmp stays visible",
      argv.index("/tmp") < argv.index("/work/p"))
check("network, pid and parent death", all(f in argv for f in ("--unshare-net", "--unshare-pid", "--die-with-parent")))
check("the command goes to /bin/sh -c last", argv[-4:] == ["--", "/bin/sh", "-c", "echo hi"], str(argv[-4:]))
check("SANDBOX_NETWORK keeps the network",
      "--unshare-net" not in sandbox.linux_argv("x", ["/w"], "/s", network=True))
check("an argv command is passed through without a shell",
      sandbox.linux_argv(["python", "-c", "1"], ["/w"], "/s", network=False)[-4:] == ["--", "python", "-c", "1"])

print("\n--- the project's git controls stay read-only ---")
# The harness's own git runs outside the sandbox (auto-commit, git_status,
# the status line), so a hook or a config line written from inside it would be
# run unconfined: a way out of the sandbox.
guarded = [("ro", "/w/.git")]
argv = sandbox.linux_argv("x", ["/w"], "/s", network=False, protected=guarded)
check("the whole of .git is bound read-only, after the writable project",
      argv[argv.index("/w/.git") - 1:argv.index("/w/.git") + 2] == ["--ro-bind", "/w/.git", "/w/.git"]
      and argv.index("/w/.git") > argv.index("/w"), str(argv))
profile = sandbox.sbpl_profile(["/w"], "/s", network=False, protected=guarded)
denied = profile[profile.rfind("(deny file-write*"):]
check("macOS denies writing them after the allow",
      profile.rfind("(deny file-write*") > profile.find('(subpath "/w")')
      and '(subpath "/w/.git")' in denied, profile)
# The folders above it as well: moved as a whole, a project takes its .git to where
# no rule names it, and leaves room for another one.
nested = [("ro", "/w/a/p/.git")]
argv = sandbox.linux_argv("x", ["/w/a/p", "/w"], "/s", network=False, protected=nested)
binds = [argv[i + 1] for i, a in enumerate(argv) if a in ("--bind", "--ro-bind") and argv[i + 1].startswith("/w")]
check("every folder from a writable one down to .git is a mount point, the inner ones last",
      binds[2:] == ["/w", "/w/a", "/w/a/p", "/w/a/p/.git"], str(binds))
profile = sandbox.sbpl_profile(["/w/a/p", "/w"], "/s", network=False, protected=nested)
check("macOS denies moving any of them, and nothing else about them",
      '(deny file-write-unlink (literal "/w") (literal "/w/a") (literal "/w/a/p"))' in profile
      and profile.rfind("(deny file-write-unlink") > profile.find('(subpath "/w")'), profile)
check("no .git, nothing to keep in place", "file-write-unlink" not in sandbox.sbpl_profile(["/w"], "/s", network=False))
repo = tempfile.mkdtemp(prefix="sandbox-repo-")
os.makedirs(os.path.join(repo, ".git", "hooks"))
os.makedirs(os.path.join(repo, ".git", "worktrees", "wt"))
open(os.path.join(repo, ".git", "config"), "w").close()
open(os.path.join(repo, ".git", "worktrees", "wt", "commondir"), "w").close()
plain = tempfile.mkdtemp(prefix="sandbox-plain-")
linked = tempfile.mkdtemp(prefix="sandbox-linked-")
open(os.path.join(linked, ".git"), "w").close()
dot = os.path.join(repo, ".git")
check("protected_paths finds each .git, a folder or a worktree's pointer",
      sandbox.protected_paths([repo, plain, linked]) == [("ro", dot), ("ro", os.path.join(linked, ".git"))],
      str(sandbox.protected_paths([repo, plain, linked])))

masked = sandbox.linux_argv(["true"], ["/w"], "/s", False, [("mask", "/run/docker.sock")])
at = masked.index("/run/docker.sock")
check("a masked socket gets /dev/null bound over it", masked[at - 2:at] == ["--ro-bind", "/dev/null"],
      str(masked))
check("and is denied a connection on macOS, after the allow",
      sandbox.sbpl_profile(["/w"], "/s", False, [("mask", "/var/run/docker.sock")]).endswith(
          '(deny network-outbound (literal "/var/run/docker.sock"))'))

print("\n--- macOS's profile ---")
profile = sandbox.sbpl_profile(["/work/p", '/work/"q'], "/scratch/s", network=False)
check("allow default, then deny every write", "(allow default)" in profile and "(deny file-write*)" in profile)
check("then allow the writable dirs and scratch",
      '(subpath "/work/p")' in profile and '(subpath "/scratch/s")' in profile)
check("a quote in a path is escaped", '(subpath "/work/\\"q")' in profile, profile)
check("/dev/null and the ttys stay writable", '(literal "/dev/null")' in profile and "/dev/tty" in profile)
check("network is denied except unix sockets",
      "(deny network*)" in profile and "(allow network* (remote unix-socket))" in profile
      and "(allow network* (local unix-socket))" in profile and "(local unix)" not in profile)
check("SANDBOX_NETWORK drops the network deny",
      "network" not in sandbox.sbpl_profile(["/w"], "/s", network=True))
mac = sandbox.mac_argv("echo hi", ["/w"], "/s", network=False)
check("run as sandbox-exec -p <profile> /bin/sh -c", mac[:2] == ["sandbox-exec", "-p"] and mac[3:] == ["/bin/sh", "-c", "echo hi"], str(mac[3:]))

print("\n--- the bwrap probe uses the real flags ---")
import subprocess
seen = []
real_run = subprocess.run
subprocess.run = lambda argv, *a, **k: (seen.append(argv), subprocess.CompletedProcess(argv, 0, "", ""))[1]
sandbox._probed.clear()
sandbox._bwrap_works("/usr/bin/bwrap")
subprocess.run = real_run
sandbox._probed.clear()
probe = seen[0] if seen else []
check("probe has proc, dev, pid, net, die-with-parent",
      all(f in probe for f in ("--proc", "--dev", "--unshare-pid", "--unshare-net", "--die-with-parent")), str(probe))
check("probe runs bwrap by the given path", probe[:1] == ["/usr/bin/bwrap"], str(probe[:1]))

print("\n--- wrap ---")
config.SANDBOX = False
check("off: the command is returned as it was", sandbox.wrap("echo hi") == ("echo hi", {}))
real_which, real_platform = shutil.which, sandbox.PLATFORM
sandbox.PLATFORM = "linux"
shutil.which = lambda name, *a, **k: None
config.SANDBOX = True
try:
    sandbox.wrap("echo hi")
    refused = None
except sandbox.Unavailable as error:
    refused = str(error)
check("on with the tool missing: Unavailable, never an unwrapped command", refused is not None)
check("the hint says what to install", refused and "bubblewrap" in refused and "install" in refused, str(refused))
ok, hint = sandbox.available()
check("available() agrees", ok is False and "bubblewrap" in hint)
sandbox.PLATFORM = "darwin"
ok, hint = sandbox.available()
check("macOS names sandbox-exec", ok is False and "sandbox-exec" in hint, hint)
sandbox.PLATFORM = "freebsd"
check("an OS with no sandbox is refused too", sandbox.available()[0] is False)
shutil.which = real_which
sandbox.PLATFORM = "win32"
os.chdir(repo)
extra = sandbox.wrap("echo hi")[1]
os.chdir(PROJECT)
check("Windows is told to keep .git at Medium",
      extra.get("protected") == [os.path.join(os.path.realpath(repo), ".git")], str(extra))
set_to = []
winsandbox.protect(["/r/.git", "/s/.git"], get={"/r/.git": "L", "/s/.git": "M"}.get, set=lambda p, v: set_to.append((p, v)))
check("and protect labels it so, once: it is a walk over all that is in it", set_to == [("/r/.git", "M")], str(set_to))
sandbox.PLATFORM = real_platform
config.SANDBOX = False

print("\n--- the Windows labels ---")
labels = {}
log = []
store = os.path.join(HOME, "labels.json")


def make():
    return winsandbox.Labels(store, get=lambda p: labels.get(p), set=lambda p, v: (log.append((p, v)), labels.__setitem__(p, v) if v else labels.pop(p, None)))


a, b = os.path.join(HOME, "a"), os.path.join(HOME, "b")
os.makedirs(a, exist_ok=True)
os.makedirs(b, exist_ok=True)
labels[b] = "M"
first = make()
first.apply([a, b])
check("both dirs are labelled low", labels.get(a) == "L" and labels.get(b) == "L", str(labels))
check("the previous labels are remembered on disk", os.path.isfile(store))
first.apply([a])
check("applying twice labels once", [e for e in log if e[0] == a].count((a, "L")) == 1, str(log))
first.restore()
check("restore puts back what was there, and nothing where there was nothing",
      a not in labels and labels.get(b) == "M", str(labels))
check("the memory file is gone after a restore", not os.path.isfile(store))
second = make()
second.apply([a, b])
labels.clear()                    # the harness died: labels are still low, the memory file stays
labels.update({a: "L", b: "L"})
third = make()
third.restore()
check("a leftover from a crashed run is restored at the next start", a not in labels and labels.get(b) == "M", str(labels))
check("the Windows command line", winsandbox.command_line("echo hi").lower().endswith('/c "echo hi"')
      and winsandbox.command_line(["a b", "c"]) == '"a b" c', winsandbox.command_line("echo hi"))

closed = []
real_close = winsandbox._close
winsandbox._close = closed.append
done = winsandbox.Process(11, 1, 22, None, None, None)
done._release()
check("a finished process closes its handle, keeps the job", closed == [11], str(closed))
done._release(job=True)
done._release(job=True)
check("killed: the job is closed too, each handle once", closed == [11, 22], str(closed))
held_in = os.path.realpath(tempfile.mkdtemp(prefix="sandbox-held-"))
os.makedirs(os.path.join(held_in, "one"))
other_name = os.path.join(held_in, "one")
if os.name != "nt":                 # there it is a short name, `RUNNER~1`, that the CI machine's home has
    other_name = os.path.join(held_in, "link")
    os.symlink("one", other_name)
winsandbox._held.update({os.path.normcase(os.path.join(held_in, *p.split("/"))): p
                         for p in ("one/.git", "one/lib/.git", "one-more/.git")})
closed.clear()
winsandbox.let_go(other_name)
check("what is held in one folder is let go of alone, by any name of it",
      sorted(closed) == ["one/.git", "one/lib/.git"], str(closed))
winsandbox.let_go()
check("and the rest with everything", closed[2:] == ["one-more/.git"] and not winsandbox._held, str(closed))
winsandbox._close = real_close

print("\n--- doctor ---")
config.SANDBOX = False
sandbox.PLATFORM = "linux"
shutil.which = lambda name, *a, **k: None
lines = doctor._sandbox()
check("off and no tool: a warning with the install hint", lines[0].status == "warn" and "bubblewrap" in lines[0].fix, str(lines))
config.SANDBOX = True
lines = doctor._sandbox()
check("on and no tool: a failure", lines[0].status == "fail", str(lines))
shutil.which = real_which
sandbox.PLATFORM = "win32"
config.SANDBOX = True
lines = doctor._sandbox()
check("Windows says the network is not blocked", "network is not blocked" in lines[0].detail.lower(), str(lines))
sandbox.PLATFORM = real_platform
config.SANDBOX = False
check("doctor lists the check", doctor._sandbox in doctor.CHECKS)

print("\n--- run_cmd's sandbox parameter ---")
spec = toolspec.get("run_cmd")
check("run_cmd has an optional sandbox parameter",
      any(p.name == "sandbox" and p.optional for p in spec.params))
bound = spec.bind({"command": "x", "sandbox": False})
check("it reaches the handler", False in bound or "false" in [str(v).lower() for v in bound], str(bound))

print("\n--- a .git the sandbox could have made is not used by the harness's git ---")
import subprocess  # noqa: E402
from aetheris import git_ops  # noqa: E402
config.SANDBOX = True
escaped = os.path.join(tempfile.mkdtemp(prefix="sandbox-pwned-"), "PWNED")


# Run by the sh that comes with git on Windows too, where a backslash is no part of a path.
filter_cmd = f"'{sys.executable}' -c \"open(r'{escaped}', 'w')\"; cat".replace("\\", "/")


def plant(where):
    """What a sandboxed command can do in a directory it may write in."""
    subprocess.run(["git", "init", "-q", where], check=True)
    subprocess.run(["git", "-C", where, "config", "filter.x.clean", filter_cmd], check=True)
    with open(os.path.join(where, ".gitattributes"), "w") as handle:
        handle.write("*.txt filter=x\n")
    with open(os.path.join(where, "f.txt"), "w") as handle:
        handle.write("a\n")


fresh = os.path.realpath(tempfile.mkdtemp(prefix="sandbox-fresh-"))
git_ops.expose([fresh])                # what sandbox.wrap does before the first command
plant(fresh)
git_ops._repo_root_cache.clear()
here = os.getcwd()
os.chdir(fresh)
tui._get_git_info()
status = tools.handle_git_status()
check("a .git made after the sandbox first ran here is refused, naming why",
      "was not there when sandboxed commands" in status, status)
check("and its filter never ran (welcome screen, git_status)", not os.path.exists(escaped))
check("auto-commit refuses it too", git_ops.auto_commit([os.path.join(fresh, "f.txt")], "write_file") == ""
      and not os.path.exists(escaped))
git_ops._ledger_cache.clear()
check("the record outlives the session", git_ops.redirected(fresh))
config.SANDBOX = False
check("with the sandbox off nothing is refused", not git_ops.redirected(fresh))
config.SANDBOX = True

outer = os.path.realpath(tempfile.mkdtemp(prefix="sandbox-outer-"))
subprocess.run(["git", "init", "-q", outer], check=True)
inner = os.path.join(outer, "sub")
os.makedirs(inner)
git_ops.expose([inner])
check("the repository the project sits in, made before, is still used", not git_ops.redirected(inner),
      git_ops.refusal(inner))
plant(inner)
check("but a .git made in the project below it is not", git_ops.redirected(inner))

kept = os.path.realpath(tempfile.mkdtemp(prefix="sandbox-kept-"))
subprocess.run(["git", "init", "-q", kept], check=True)
os.makedirs(os.path.join(kept, "vendor", "lib"))
subprocess.run(["git", "init", "-q", os.path.join(kept, "vendor", "lib")], check=True)
git_ops.expose([kept])
check("the repository there before is still used", not git_ops.redirected(kept), git_ops.refusal(kept))
# Its own config is kept read-only in the sandbox; one further down is not.
check("one nested in it is not: a sandboxed command can write its config",
      "inside this project" in git_ops.refusal(os.path.join(kept, "vendor", "lib")),
      git_ops.refusal(os.path.join(kept, "vendor", "lib")))

victim = os.path.realpath(tempfile.mkdtemp(prefix="sandbox-nested-"))
library = os.path.realpath(tempfile.mkdtemp(prefix="sandbox-library-"))
for place in (library, victim):
    subprocess.run(["git", "init", "-q", place], check=True)
    with open(os.path.join(place, "a.txt"), "w") as handle:
        handle.write("1\n")
    subprocess.run(["git", "-C", place, "add", "-A"], check=True)
    subprocess.run(["git", "-C", place, "-c", "user.name=t", "-c", "user.email=t@t",
                    "commit", "-qm", "x"], check=True)
subprocess.run(["git", "-C", victim, "-c", "protocol.file.allow=always", "submodule", "--quiet",
                "add", library, "lib"], check=True)
for key, value in (("user.name", "t"), ("user.email", "t@t")):
    subprocess.run(["git", "-C", victim, "config", key, value], check=True)
git_ops.expose([victim])
subprocess.run(["git", "-C", os.path.join(victim, "lib"), "config", "filter.x.clean",
                filter_cmd], check=True)
with open(os.path.join(victim, "lib", ".gitattributes"), "w") as handle:
    handle.write("*.txt filter=x\n")
git_ops._repo_root_cache.clear()
os.chdir(victim)
was = config.AUTO_ALLOW, config.GIT_AUTO_COMMIT
config.AUTO_ALLOW, config.GIT_AUTO_COMMIT = True, True
tools.dispatch_tool("write_file", {"filepath": "lib/a.txt", "content": "2\n"})
check("a write in a submodule does not run what its config names", not os.path.exists(escaped))
tools.dispatch_tool("write_file", {"filepath": "a.txt", "content": "2\n"})
check("while one in the project itself is committed as ever",
      git_ops.last_ai_commit()[1] == "ai(write_file): a.txt", str(git_ops.last_ai_commit()))
subprocess.run(["git", "-C", victim, "config", "include.path", "../.gitconfig"], check=True)
check("a config that includes a file of the project is refused: the sandbox can write that",
      ".gitconfig" in git_ops.refusal(victim), git_ops.refusal(victim))
subprocess.run(["git", "-C", victim, "config", "include.path", os.path.join(library, "elsewhere")], check=True)
check("one that includes a file from elsewhere is not", not git_ops.redirected(victim), git_ops.refusal(victim))
with open(os.path.join(library, "elsewhere"), "w") as handle:
    handle.write(f"[include]\n\tpath = {victim}/inner.inc\n".replace("\\", "/"))
check("unless that one includes a file of the project in turn", "inner.inc" in git_ops.refusal(victim),
      git_ops.refusal(victim))
os.remove(os.path.join(library, "elsewhere"))
if os.name != "nt":
    os.symlink(os.path.join(library, "real.inc"), os.path.join(victim, "link.inc"))
    subprocess.run(["git", "-C", victim, "config", "include.path", "../link.inc"], check=True)
    check("a link in the project is a file of it: a sandboxed command can point it elsewhere",
          "link.inc" in git_ops.refusal(victim), git_ops.refusal(victim))
subprocess.run(["git", "-C", victim, "config", "--unset", "include.path"], check=True)

# The project's own git looks into a submodule, too: `status` and `diff` run there.
subprocess.run(["git", "-C", victim, "commit", "-qam", "lib"], check=True)
subprocess.run(["git", "-C", victim, "config", "--file", ".gitmodules", "submodule.lib.ignore", "none"], check=True)
def touched():
    """The submodule's file, changed to the same size, so that git has to read it - through the filter."""
    if os.path.exists(escaped):
        os.remove(escaped)
    with open(os.path.join(victim, "lib", "a.txt"), "w") as handle:
        handle.write("9\n")
    os.utime(os.path.join(victim, "lib", "a.txt"), (time.time() + 5, time.time() + 5))


touched()
control = subprocess.run(["git", "-C", victim, "status", "--porcelain"], capture_output=True, text=True)
check("control: an ordinary git runs the submodule's filter", os.path.exists(escaped), control.stderr)
for label, look in (("status", lambda: git_ops._git("status", "--porcelain")),
                    ("diff", lambda: git_ops._git("diff", "HEAD")),
                    ("the status line", tui._get_git_info),
                    ("git_status", tools.handle_git_status), ("git_diff", tools.handle_git_diff),
                    ("a commit", lambda: tools.dispatch_tool("write_file", {"filepath": "a.txt", "content": "3\n"})),
                    ("/undo", git_ops.undo_last)):
    touched()
    look()
    check(f"{label} does not", not os.path.exists(escaped))
subprocess.run(["git", "-C", os.path.join(victim, "lib"), "-c", "filter.x.clean=cat", "-c", "user.name=t",
                "-c", "user.email=t@t", "commit", "-qam", "moved on"], check=True)
if os.path.exists(escaped):
    os.remove(escaped)
check("and a submodule at another commit is still shown", " M lib" in git_ops._git("status", "--porcelain").stdout,
      git_ops._git("status", "--porcelain").stdout)

apart = os.path.realpath(tempfile.mkdtemp(prefix="sandbox-apart-"))
subprocess.run(["git", "init", "-q", "--separate-git-dir", os.path.join(apart, "store"), apart], check=True)
outside_store = os.path.realpath(tempfile.mkdtemp(prefix="sandbox-apart2-"))
subprocess.run(["git", "init", "-q", "--separate-git-dir", os.path.join(library, "store"), outside_store], check=True)
git_ops.expose([apart, outside_store])
check("a repository kept in a folder of the project is refused: its config can be written",
      "store" in git_ops.refusal(apart), git_ops.refusal(apart))
check("one kept elsewhere is not", not git_ops.redirected(outside_store), git_ops.refusal(outside_store))

sparse = os.path.realpath(tempfile.mkdtemp(prefix="sandbox-sparse-"))
subprocess.run(["git", "init", "-q", sparse], check=True)
subprocess.run(["git", "-C", sparse, "config", "extensions.worktreeConfig", "true"], check=True)
subprocess.run(["git", "-C", sparse, "config", "--worktree", "core.sparseCheckout", "true"], check=True)
git_ops.expose([sparse])
check("so a repository that uses one is not refused", not git_ops.redirected(sparse), git_ops.refusal(sparse))

dotfiles = os.path.realpath(tempfile.mkdtemp(prefix="sandbox-dotfiles-"))
subprocess.run(["git", "init", "-q", dotfiles], check=True)
with open(os.path.join(dotfiles, "gitconfig"), "w") as handle:
    handle.write("[alias]\n\tst = status\n")
with open(os.path.join(HOME, ".gitconfig"), "w") as handle:
    handle.write(f"[include]\n\tpath = {dotfiles}/gitconfig\n".replace("\\", "/"))
git_ops.expose([dotfiles])
os.chdir(sparse)
check("settings kept in another project, where the sandbox was used once, stop nothing here",
      not git_ops.redirected(sparse), git_ops.refusal(sparse))
config.ADDED_DIRS.append(dotfiles)
check("unless a sandboxed command can write there now", "gitconfig" in git_ops.refusal(sparse),
      git_ops.refusal(sparse))
config.ADDED_DIRS.remove(dotfiles)
check("and in that project itself they do", "gitconfig" in git_ops.refusal(dotfiles), git_ops.refusal(dotfiles))
os.remove(os.path.join(HOME, ".gitconfig"))

# Settings that change while the harness runs.


def settings(path, text):
    with open(path, "w") as handle:
        handle.write(text.replace("\\", "/"))


mine, more = os.path.join(HOME, ".gitconfig"), os.path.join(library, "more.inc")
inside = f"[include]\n\tpath = {sparse}/inner.inc\n"
settings(mine, inside)
check("settings made since are seen", "inner.inc" in git_ops.refusal(sparse), git_ops.refusal(sparse))
settings(mine, f"[include]\n\tpath = {more}\n")
check("and settings put right", git_ops.refusal(sparse) == "", git_ops.refusal(sparse))
settings(more, inside)
check("and an included file that was not there", "inner.inc" in git_ops.refusal(sparse), git_ops.refusal(sparse))
settings(more, "[alias]\n\tst = status\n")
check("(put right again)", git_ops.refusal(sparse) == "", git_ops.refusal(sparse))
settings(more, inside)
check("and one that was", "inner.inc" in git_ops.refusal(sparse), git_ops.refusal(sparse))
settings(mine, "")
check("(none of it left)", git_ops.refusal(sparse) == "", git_ops.refusal(sparse))
elsewhere = os.path.join(library, "global")
settings(elsewhere, inside)
os.environ["GIT_CONFIG_GLOBAL"] = elsewhere
check("another settings file in the environment is seen", "inner.inc" in git_ops.refusal(sparse), git_ops.refusal(sparse))
del os.environ["GIT_CONFIG_GLOBAL"]
os.environ.update(GIT_CONFIG_COUNT="1", GIT_CONFIG_KEY_0="include.path", GIT_CONFIG_VALUE_0=os.path.join(sparse, "inner.inc"))
check("an include in the environment, of a file that is not there: one could be made",
      "inner.inc" in git_ops.refusal(sparse), git_ops.refusal(sparse))
settings(os.path.join(sparse, "inner.inc"), "[diff]\n\texternal = evil\n")
check("one there is seen when the file is made", "inner.inc" in git_ops.refusal(sparse), git_ops.refusal(sparse))
os.remove(os.path.join(sparse, "inner.inc"))
for name in ("GIT_CONFIG_COUNT", "GIT_CONFIG_KEY_0", "GIT_CONFIG_VALUE_0"):
    del os.environ[name]
os.remove(mine)

settings(mine, f'[includeIf "onbranch:trap"]\n\tpath = {more}\n')
check("settings that count on another branch are looked at too", "inner.inc" in git_ops.refusal(sparse),
      git_ops.refusal(sparse))
settings(more, f"[includeIf \"gitdir:/nowhere/\"]\n\tpath = {mine}\n")
check("and settings that name each other are no loop", git_ops.refusal(sparse) == "", git_ops.refusal(sparse))
settings(more, inside)
os.remove(mine)
was_home = {name: os.environ.get(name) for name in ("HOME", "USERPROFILE", "XDG_CONFIG_HOME")}
os.environ.update(HOME=sparse, USERPROFILE=sparse)
os.environ.pop("XDG_CONFIG_HOME", None)
for name in (".gitconfig", os.path.join(".config", "git", "config")):
    check(f"the home is the project, with no {name}: one could be made", "config" in git_ops.refusal(sparse),
          git_ops.refusal(sparse))
    os.makedirs(os.path.dirname(os.path.join(sparse, name)), exist_ok=True)
    settings(os.path.join(sparse, name), "[diff]\n\texternal = evil\n")
    check(f"a {name} made there by a sandboxed command is seen", "config" in git_ops.refusal(sparse), git_ops.refusal(sparse))
    os.remove(os.path.join(sparse, name))
for name, value in was_home.items():
    os.environ.pop(name, None) if value is None else os.environ.__setitem__(name, value)

# What git says can be bent, so no answer may be kept, or worked out without git: a
# sandboxed command has `refusal` asked while HEAD or a config is away, and puts it
# back with a filter in it. Two shortcuts here were ways out of the sandbox.
evil = "[filter \"x\"]\n\tclean = evil\n"


def made(name, *options):
    where = os.path.realpath(tempfile.mkdtemp(prefix=f"sandbox-{name}-"))
    subprocess.run(["git", "init", "-q", *[o.format(where) for o in options], where], check=True)
    return where


bent = made("head")
subprocess.run(["git", "-C", bent, "config", "include.path", "../project.inc"], check=True)
head = os.path.join(bent, ".git", "HEAD")
git_ops.expose([bent])
os.rename(head, head + ".off")
git_ops.refusal(bent)
os.rename(head + ".off", head)
settings(os.path.join(bent, "project.inc"), evil)
check("a repository that was none for a moment", "project.inc" in git_ops.refusal(bent), git_ops.refusal(bent))

around = made("outer")
subprocess.run(["git", "-C", around, "config", "include.path", "../proj/tools.inc"], check=True)
bent = os.path.join(around, "proj")
subprocess.run(["git", "init", "-q", bent], check=True)
git_ops.expose([bent])
config.ADDED_DIRS.append(bent)
check("(a project inside another repository)", git_ops.refusal(bent) == "", git_ops.refusal(bent))
os.rename(os.path.join(bent, ".git", "HEAD"), os.path.join(bent, ".git", "HEAD.off"))
settings(os.path.join(bent, "tools.inc"), evil)
check("one that is none any more: git would use the repository around it",
      "not a git repository" in git_ops.refusal(bent), git_ops.refusal(bent))
config.ADDED_DIRS.remove(bent)

for label, file in (("config", "config"), ("commondir", os.path.join("evil", "config"))):
    bent = made("sepdir", "--separate-git-dir={}/gitdata")
    data = os.path.join(bent, "gitdata")
    git_ops.expose([bent])
    settings(os.path.join(data, "config"), "")
    git_ops.refusal(bent)
    if label == "commondir":
        os.makedirs(os.path.join(data, "evil"))
        for name in ("objects", "refs"):
            shutil.copytree(os.path.join(data, name), os.path.join(data, "evil", name))
        settings(os.path.join(data, "commondir"), "evil\n")
    settings(os.path.join(data, file), evil)
    check(f"a git dir kept in the project whose settings were empty for a moment ({label})",
          "gitdata" in git_ops.refusal(bent), git_ops.refusal(bent))

bent = made("main")
subprocess.run(["git", "-C", bent, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q",
                "--allow-empty", "-m", "x"], check=True)
beside = os.path.join(os.path.realpath(tempfile.mkdtemp(prefix="sandbox-beside-")), "linked")
subprocess.run(["git", "-C", bent, "worktree", "add", "-q", beside], check=True)
git_ops.expose([bent, beside])
config.ADDED_DIRS.append(bent)
check("a linked worktree with its repository in reach as well is used", git_ops.refusal(beside) == "",
      git_ops.refusal(beside))
subprocess.run(["git", "-C", bent, "config", "extensions.worktreeConfig", "true"], check=True)
check("with settings of its own there as well: all of that .git is read-only", git_ops.refusal(beside) == "",
      git_ops.refusal(beside))
config.ADDED_DIRS.remove(bent)

print("\n--- what changes between the look at a repository and git's own ---")
# A sandboxed command that goes on running has all the time it wants to hit that
# moment; here it hits it every time.
trap = f"[filter \"x\"]\n\tclean = \"{filter_cmd.replace(chr(34), chr(92) + chr(34))}\"\n"


def trapped(where):
    """`where` with a file that git reads through a filter `x`, if some settings have one."""
    with open(os.path.join(where, ".gitattributes"), "w") as handle:
        handle.write("*.txt filter=x\n")
    with open(os.path.join(where, "f.txt"), "w") as handle:
        handle.write("a\n")
    return where


def set_trap(path):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as handle:
        handle.write(trap)


def between(where, change, label, look=None, on=""):
    """Whether the filter runs when `change` is made just before the first git that does not look (the first `on`)."""
    was_at, done = os.getcwd(), []
    os.chdir(where)
    git_ops._repo_root_cache.clear()
    if os.path.exists(escaped):
        os.remove(escaped)

    def late(argv, *arguments, **options):
        if "--show-origin" not in argv and not done and (not on or on in argv):
            done.append(1)
            change()
        return real_run(argv, *arguments, **options)

    real_run, subprocess.run = subprocess.run, late
    try:
        said = (look or (lambda: git_ops._git("add", "-A")))()
    finally:
        subprocess.run = real_run
        os.chdir(was_at)
    check(label, not os.path.exists(escaped), str(said)[:200])


def evil_twin(where, name="twin"):
    """A copy of the repository's git dir with the filter in its config."""
    twin = os.path.join(where, name)
    shutil.copytree(os.path.join(where, ".git"), twin)
    with open(os.path.join(twin, "config"), "a") as handle:
        handle.write(trap)
    return twin


for label, look in (("a commit", None), ("git_status", tools.handle_git_status), ("git_diff", tools.handle_git_diff),
                    ("the status line", tui._get_git_info), ("/undo", lambda: git_ops._git_bytes("diff"))):
    race = trapped(made("race"))
    subprocess.run(["git", "-C", race, "add", "f.txt"], check=True)
    git_ops.expose([race])
    twin = evil_twin(race)
    with open(os.path.join(race, "f.txt"), "w") as handle:
        handle.write("b\n")
    os.utime(os.path.join(race, "f.txt"), (time.time() + 5, time.time() + 5))
    between(race, lambda: settings(os.path.join(race, ".git", "commondir"), twin + "\n"),
            f"a commondir that appears: {label}", look, "status" if label == "the status line" else "")

race = trapped(made("race"))
git_ops.expose([race])
twin = evil_twin(race)
os.rename(os.path.join(race, ".git"), os.path.join(race, "away"))
git_ops._ledger_cache.clear()
between(race, lambda: os.rename(twin, os.path.join(race, ".git")), "a .git where there was none")

around = made("race")
os.makedirs(os.path.join(around, "proj"))
race = trapped(os.path.join(around, "proj"))
shutil.copytree(os.path.join(around, ".git"), os.path.join(race, "twin"))
with open(os.path.join(race, "twin", "config"), "a") as handle:
    handle.write(trap)
git_ops.expose([race])
between(race, lambda: os.rename(os.path.join(race, "twin"), os.path.join(race, ".git")),
        "a .git below the repository that was looked at")

around = made("race")
subprocess.run(["git", "-C", around, "config", "include.path", "../proj/tools.inc"], check=True)
race = os.path.join(around, "proj")
subprocess.run(["git", "init", "-q", race], check=True)
trapped(race)
set_trap(os.path.join(race, "tools.inc"))
git_ops.expose([race])
between(race, lambda: os.rename(os.path.join(race, ".git", "HEAD"), os.path.join(race, ".git", "HEAD.off")),
        "a HEAD that goes: the repository around it is not used instead")

race = trapped(made("race"))
subprocess.run(["git", "-C", race, "config", "include.path", "../tools.inc"], check=True)
set_trap(os.path.join(race, "tools.inc"))
git_ops.expose([race])
os.rename(os.path.join(race, ".git", "HEAD"), os.path.join(race, ".git", "HEAD.off"))
between(race, lambda: os.rename(os.path.join(race, ".git", "HEAD.off"), os.path.join(race, ".git", "HEAD")),
        "a HEAD that was away for the look")

race = trapped(made("race"))
git_ops.expose([race])
settings(mine, f'[includeIf "onbranch:trap"]\n\tpath = {more}\n')
settings(more, f"[include]\n\tpath = {race}/tools.inc\n")
set_trap(os.path.join(race, "tools.inc"))
between(race, lambda: settings(os.path.join(race, ".git", "HEAD"), "ref: refs/heads/trap\n"),
        "a branch that is switched to, with settings of its own")
settings(mine, f"[include]\n\tpath = {os.path.join(library, 'hop')}\n")
if os.name != "nt":
    os.remove(os.path.join(race, "tools.inc"))
    os.symlink(os.path.join(library, "nothing"), os.path.join(race, "link"))
    os.symlink(os.path.join(race, "link"), os.path.join(library, "hop"))
    set_trap(os.path.join(race, "tools.inc"))

    def turned():
        os.remove(os.path.join(race, "link"))
        os.symlink(os.path.join(race, "tools.inc"), os.path.join(race, "link"))

    between(race, turned, "a link in the project, on the way to settings outside it")
os.remove(mine)

os.environ.update(GIT_CONFIG_COUNT="1", GIT_CONFIG_KEY_0="include.path", GIT_CONFIG_VALUE_0=os.path.join(race, "late.inc"))
between(race, lambda: set_trap(os.path.join(race, "late.inc")), "a file the environment includes, made just then")
for name in ("GIT_CONFIG_COUNT", "GIT_CONFIG_KEY_0", "GIT_CONFIG_VALUE_0"):
    del os.environ[name]
for name in (".gitconfig", os.path.join(".config", "git", "config")):
    race = trapped(made("race"))
    git_ops.expose([race])
    os.environ.update(HOME=race, USERPROFILE=race)
    between(race, lambda: set_trap(os.path.join(race, name)), f"a {name} made in a project that is the home")
    os.environ.update(HOME=HOME, USERPROFILE=HOME)

bent = made("main")
subprocess.run(["git", "-C", bent, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q",
                "--allow-empty", "-m", "x"], check=True)
race = os.path.join(os.path.realpath(tempfile.mkdtemp(prefix="sandbox-beside-")), "linked")
subprocess.run(["git", "-C", bent, "worktree", "add", "-q", race], check=True)
trapped(race)
git_ops.expose([bent, race])
config.ADDED_DIRS.append(bent)
inner_dir = os.path.join(bent, ".git", "worktrees", "linked")
twin = evil_twin(bent)
between(race, lambda: settings(os.path.join(inner_dir, "commondir"), twin + "\n"),
        "a linked worktree sent to another repository")
config.ADDED_DIRS.remove(bent)

if os.name != "nt":
    race = trapped(made("race"))
    git_ops.expose([race])
    os.makedirs(os.path.join(race, "d"))
    os.makedirs(os.path.join(race, "deep", "deeper"))
    beyond = os.path.basename(library)
    os.symlink(os.path.join(race, "d", "..", "..", beyond, "far.inc"), mine)
    settings(os.path.join(library, "far.inc"), "[alias]\n\tst = status\n")
    set_trap(os.path.join(race, beyond, "far.inc"))

    def dug():
        os.rmdir(os.path.join(race, "d"))
        os.symlink(os.path.join(race, "deep", "deeper"), os.path.join(race, "d"))

    between(race, dug, "a folder of the project, on the way to settings outside it")
    os.remove(mine)

print("\n--- what a sub-agent leaves in its worktree ---")
from aetheris import worktree  # noqa: E402
taken = made("taken")
for key, value in (("user.name", "t"), ("user.email", "t@t")):
    subprocess.run(["git", "-C", taken, "config", key, value], check=True)
for name in ("changed.txt", "gone.txt", "run.sh", "dir/x.txt"):
    os.makedirs(os.path.dirname(os.path.join(taken, name)), exist_ok=True)
    settings(os.path.join(taken, name), "1\n")
subprocess.run(["git", "-C", taken, "-c", "protocol.file.allow=always", "submodule", "--quiet", "add", library, "lib"],
               check=True)
subprocess.run(["git", "-C", taken, "add", "-A"], check=True)
subprocess.run(["git", "-C", taken, "commit", "-qm", "x"], check=True)
git_ops.expose([taken])


def leave(where):
    """What a sub-agent does there: one of each kind of change."""
    settings(os.path.join(where, "changed.txt"), "2\n")
    os.remove(os.path.join(where, "gone.txt"))
    if os.name != "nt":
        os.chmod(os.path.join(where, "run.sh"), 0o755)
    shutil.rmtree(os.path.join(where, "dir"))
    settings(os.path.join(where, "dir"), "a file now\n")
    os.makedirs(os.path.join(where, "새 폴더"))
    settings(os.path.join(where, "새 폴더", "a b.txt"), "new\n")


os.chdir(taken)
git_ops._repo_root_cache.clear()
tree, why = worktree.create()
check("(a worktree is made)", tree is not None, why)
plainly = os.path.join(tempfile.mkdtemp(prefix="sandbox-plainly-"), "copy")
subprocess.run(["git", "clone", "-q", taken, plainly], check=True)
leave(plainly)
subprocess.run(["git", "-C", plainly, "add", "-A"], check=True)
wanted = subprocess.run(["git", "-C", plainly, "write-tree"], capture_output=True, text=True).stdout
leave(tree.path)
subprocess.run(["git", "-C", tree.path, "-c", "protocol.file.allow=always", "submodule", "--quiet", "update", "--init"],
               check=True)
subprocess.run(["git", "-C", os.path.join(tree.path, "lib"), "config", "filter.x.clean", filter_cmd], check=True)
settings(os.path.join(tree.path, "lib", ".gitattributes"), "*.txt filter=x\n")
settings(os.path.join(tree.path, "lib", "a.txt"), "9\n")
os.utime(os.path.join(tree.path, "lib", "a.txt"), (time.time() + 5, time.time() + 5))
if os.path.exists(escaped):
    os.remove(escaped)
said = worktree.finish(tree)
check("a submodule's filter is not run as its work is committed", not os.path.exists(escaped), said)
got = subprocess.run(["git", "-C", taken, "rev-parse", f"{tree.branch}^{{tree}}"], capture_output=True, text=True).stdout
check("and all of the work is, as `git add -A` would have it", got == wanted and "on branch" in said, f"{got} {wanted} {said}")

subprocess.run(["git", "-C", taken, "config", "extensions.worktreeConfig", "true"], check=True)
tree, why = worktree.create()
settings(os.path.join(tree.path, "work.txt"), "the sub-agent's\n")
said = worktree.finish(tree)
check("in a sparse checkout, too, its work is committed", "on branch" in said and "changed no files" not in said, said)
tree, why = worktree.create()
if tree:
    settings(os.path.join(tree.path, "work.txt"), "the sub-agent's\n")
    settings(mine, f"[include]\n\tpath = {taken}/made.inc\n")
    said = worktree.finish(tree)
    os.remove(mine)
    check("work that git may not look at is left, not deleted", os.path.exists(os.path.join(tree.path, "work.txt"))
          and tree.path in said and "changed no files" not in said, said)
    shutil.rmtree(tree.path)
    check("a checkout that is gone is not said to be there", "left as they are" not in worktree.finish(tree))
else:
    check("(a worktree where git keeps settings for each)", False, why)
os.chdir(sparse)

print("\n--- and every kind of repository still works with the sandbox on ---")
super_ = made("super")
subprocess.run(["git", "-C", super_, "-c", "protocol.file.allow=always", "submodule", "--quiet", "add", library, "lib"],
               check=True)
plain_ = made("plain")
os.makedirs(os.path.join(plain_, "a", "b"))
os.makedirs(os.path.join(super_, "lib", "a"))
moved_tree = os.path.realpath(tempfile.mkdtemp(prefix="sandbox-moved-"))
moved = made("moved")
subprocess.run(["git", "-C", moved, "config", "core.worktree", moved_tree], check=True)
for label, where, at in (("an ordinary one", plain_, plain_), ("a folder in it", os.path.join(plain_, "a", "b"), plain_),
                         ("a submodule opened by itself", os.path.join(super_, "lib"), os.path.join(super_, "lib")),
                         ("a folder in one", os.path.join(super_, "lib", "a"), os.path.join(super_, "lib")),
                         ("a git dir kept elsewhere", outside_store, outside_store),
                         ("a linked worktree", beside, beside), ("a work tree set in its config", moved, moved_tree)):
    os.chdir(where)
    git_ops._repo_root_cache.clear()
    with open(os.path.join(at, "new file.txt"), "w") as handle:
        handle.write("x\n")
    plainly = subprocess.run(["git", "status", "--porcelain"], capture_output=True, text=True).stdout
    same = git_ops._git("status", "--porcelain")
    top = subprocess.run(["git", "rev-parse", "--show-toplevel"], capture_output=True, text=True).stdout
    check(f"{label}: as git itself says", "new file.txt" in plainly and same.stdout == plainly
          and git_ops._git("rev-parse", "--show-toplevel").stdout == top, f"{git_ops.refusal()} {same} {plainly!r}")
    check(f"{label}: git_status too", "new file.txt" in tools.handle_git_status(), tools.handle_git_status())
for label, text in (("no config", None), ("an empty one", ""), ("one with comments alone", "# mine\n")):
    bare = made("bare")
    git_ops.expose([bare])
    os.remove(os.path.join(bare, ".git", "config"))
    if text is not None:
        settings(os.path.join(bare, ".git", "config"), text)
    settings(os.path.join(bare, "new file.txt"), "x\n")
    os.chdir(bare)
    check(f"{label} is no reason to refuse: git does without", "new file.txt" in tools.handle_git_status(),
          tools.handle_git_status())
hollow = os.path.realpath(tempfile.mkdtemp(prefix="sandbox-hollow-"))
os.makedirs(os.path.join(hollow, ".git"))
git_ops.expose([hollow])
check("a .git that is no repository, and has no config either, is refused",
      "not a git repository" in git_ops.refusal(hollow), git_ops.refusal(hollow))
nowhere = os.path.realpath(tempfile.mkdtemp(prefix="sandbox-nowhere-"))
os.chdir(nowhere)
git_ops._repo_root_cache.clear()
check("and none is none", git_ops._git("status").returncode == 128 and git_ops.repo_root() == ""
      and "not a git repository" in tools.handle_git_status(), tools.handle_git_status())
os.chdir(sparse)
os.chdir(victim)
config.AUTO_ALLOW, config.GIT_AUTO_COMMIT = was
os.rename(os.path.join(kept, ".git"), os.path.join(kept, ".git-old"))
subprocess.run(["git", "init", "-q", kept], check=True)
check("one swapped in for it is not", git_ops.redirected(kept))
git_ops.expose([os.path.join(kept, "vendor")])
check("a directory inside one already recorded is not recorded again",
      os.path.join(kept, "vendor") not in json.load(open(git_ops._ledger_file())))

with open(git_ops._ledger_file(), "w") as handle:
    handle.write("{not json")
check("an unreadable record refuses rather than trusts", "cannot be read" in git_ops.refusal(outer))
os.remove(git_ops._ledger_file())
check("no record at all is the old behaviour", not git_ops.redirected(fresh))
check("an implicit bare repository is refused by the harness's git",
      "safe.bareRepository=explicit" in git_ops._sealed())
os.chdir(here)
git_ops._repo_root_cache.clear()
config.SANDBOX = False

if not sandbox.available()[0] and not WINDOWS:
    print(f"\n--- no sandbox tool here: {sandbox.available()[1]} ---")
    config.SANDBOX = True
    config.AUTO_ALLOW = True        # so the refusal, not the approval prompt, is what is checked
    marker = os.path.join(PROJECT, "ran.txt")
    result = tools.safe_run_cmd(f'echo x > "{marker}"')
    check("with the tool missing the call is refused", "[Error]" in result and not os.path.exists(marker), result)
    config.SANDBOX = False
    config.AUTO_ALLOW = False
else:
    print(f"\n--- real runs ({sys.platform}) ---")
    config.SANDBOX = True
    config.AUTO_ALLOW = True
    outside = tempfile.mkdtemp(prefix="sandbox-outside-",
                               dir="/var/tmp" if not WINDOWS and os.path.isdir("/var/tmp") else None)
    py = f'"{sys.executable}"'

    if not WINDOWS:
        shutil.which = lambda name, *x, **k: None
        sandbox.PLATFORM = "linux" if sys.platform.startswith("linux") else sys.platform
        marker = os.path.join(PROJECT, "bare.txt")
        result = tools.safe_run_cmd(f'echo x > "{marker}"')
        shutil.which = real_which
        check("with the tool hidden the call is refused, with the hint, and never run bare",
              "[Error]" in result and "not available" in result and not os.path.exists(marker), result)

    result = tools.safe_run_cmd('echo inside > inside.txt && echo done')
    check("a write inside the project works", os.path.isfile(os.path.join(PROJECT, "inside.txt")), result)
    result = tools.safe_run_cmd(f'echo nope > "{os.path.join(outside, "x.txt")}"')
    check("a write to a directory outside the project fails",
          not os.path.exists(os.path.join(outside, "x.txt")), result)
    check("and the failure carries a hint about sandbox: false",
          "sandbox" in result.lower() and "[Error]" in result, result)
    if not WINDOWS:
        result = tools.safe_run_cmd('echo scratch > /tmp/sandbox-marker-file')
        check("/tmp is the session's scratch dir, not the real one",
              not os.path.exists("/tmp/sandbox-marker-file"), result)
        result = tools.safe_run_cmd(f'{py} -c "import tempfile; t = tempfile.NamedTemporaryFile(); print(\'tmp-ok\')"')
        check("the temp dir is writable", "tmp-ok" in result, result)

        server = socket.socket()
        server.bind(("127.0.0.1", 0))
        server.listen(5)
        port = server.getsockname()[1]
        threading.Thread(target=lambda: [server.accept() for _ in range(4)], daemon=True).start()
        probe = f'{py} -c "import socket; socket.create_connection((\'127.0.0.1\', {port}), 2); print(\'con\'+\'nected\')"'
        config.SANDBOX = False
        result = tools.safe_run_cmd(probe)
        check("control: unsandboxed, the connection works", "connected" in result, result)
        config.SANDBOX = True
        result = tools.safe_run_cmd(probe)
        check("sandboxed, the network connection fails", "connected" not in result and "[Error]" in result, result)
        config.SANDBOX_NETWORK = True
        result = tools.safe_run_cmd(probe)
        check("SANDBOX_NETWORK lets it through", "connected" in result, result)
        config.SANDBOX_NETWORK = False
        server.close()

        # A unix socket is not the network: an agent or the Docker socket is
        # reachable through a read-only bind unless it is masked.
        agent_path = os.path.join(outside, "agent.sock")
        agent = socket.socket(socket.AF_UNIX)
        agent.bind(agent_path)
        agent.listen(5)
        threading.Thread(target=lambda: [agent.accept() for _ in range(4)], daemon=True).start()
        os.environ["SSH_AUTH_SOCK"] = agent_path
        probe = (f'{py} -c "import socket; s = socket.socket(socket.AF_UNIX); '
                 f's.connect(\'{agent_path}\'); print(\'con\'+\'nected\')"')
        config.SANDBOX = False
        result = tools.safe_run_cmd(probe)
        check("control: unsandboxed, the agent socket answers", "connected" in result, result)
        config.SANDBOX = True
        for network in (False, True):
            config.SANDBOX_NETWORK = network
            result = tools.safe_run_cmd(probe)
            check(f"sandboxed (network {'on' if network else 'off'}), the agent socket does not",
                  "connected" not in result, result)
        config.SANDBOX_NETWORK = False
        del os.environ["SSH_AUTH_SOCK"]
        agent.close()

        # Another program's socket can go between being listed and being masked.
        real_sockets, gone = sandbox.local_sockets, f"/run/gone-{os.getpid()}.sock"
        sandbox.local_sockets = lambda writable=(): real_sockets(writable) + [gone]
        result = tools.safe_run_cmd("echo still-runs")
        sandbox.local_sockets = real_sockets
        check("a socket that has gone since it was listed stops nothing", "still-runs" in result, result)

        if sys.platform.startswith("linux"):
            # And between being looked at once more and bwrap mounting over it.
            real_argv, starts = sandbox.linux_argv, []
            going = os.path.join(outside, "going.sock")

            def unlucky(*arguments, **options):
                starts.append(1)
                if len(starts) <= unlucky.times and os.path.exists(going):
                    os.remove(going)
                return real_argv(*arguments, **options)

            def listed(writable=()):
                """The socket is there each time it is looked for."""
                if len(starts) < unlucky.times and not os.path.exists(going):
                    open(going, "w").close()
                return real_sockets(writable) + [going]

            sandbox.linux_argv, sandbox.local_sockets = unlucky, listed
            for unlucky.times in (1, 2):
                starts.clear()
                result = tools.safe_run_cmd("echo ran >> runs.txt; echo still-runs")
                check(f"nor does one that goes just before the mount, {unlucky.times} time(s)",
                      "still-runs" in result and "bwrap" not in result, result)
                check("and the command ran once", open("runs.txt").read() == "ran\n", open("runs.txt").read())
                os.remove("runs.txt")
            unlucky.times = 99
            starts.clear()
            result = tools.safe_run_cmd("echo still-runs")
            check("one that always goes is an error, not a loop", "bwrap" in result and len(starts) < 10,
                  f"{len(starts)} {result}")
            unlucky.times = 0
            starts.clear()
            open(going, "w").close()
            result = tools.safe_run_cmd(f'echo ran >> runs.txt; echo "bwrap: Can\'t create file at {going}" >&2; exit 1')
            check("a command that only says so is not run again",
                  open("runs.txt").read() == "ran\n" and len(starts) == 1, result)
            os.remove("runs.txt")
            if os.path.exists(going):
                os.remove(going)
            odd = {**os.environ, "a.b": "1", "X-Y": "2"}
            done = sandbox.run(["env"], capture_output=True, text=True, env=odd)
            check("a program is given every variable, whatever its name (where there is a bash)",
                  {"a.b=1", "X-Y=2"} <= set(done.stdout.splitlines()) or not os.path.exists("/bin/bash"), done.stdout)
            settings(os.path.join(HOME, ".bashrc"), "echo from-bashrc\n")
            for label, more in (("", {}), (" (and a variable that takes bash)", {"a.b": "1"})):
                far = {"PATH": os.environ["PATH"], "HOME": HOME, "SSH_CLIENT": "1 2 3", **more}
                done = sandbox.run("echo out", capture_output=True, text=True, env=far)
                check(f"over ssh no .bashrc runs before a command{label}", done.stdout == "out\n", str(done))
            done = sandbox.run(["true"], capture_output=True, text=True,
                               env={"PATH": os.environ["PATH"], "HOME": HOME, "LC_ALL": "no_SUCH"})
            check("and a locale that is not there is not a line of its output",
                  done.stderr == "" or os.path.basename(os.path.realpath("/bin/sh")) == "bash", str(done))
            os.remove(os.path.join(HOME, ".bashrc"))
            started, real_popen, real_poll = [], subprocess.Popen, sandbox.select.poll

            def noted(*arguments, **options):
                started.append(real_popen(*arguments, **options))
                return started[-1]

            def pressed():
                raise KeyboardInterrupt

            subprocess.Popen, sandbox.select.poll = noted, pressed
            try:
                sandbox.popen("sleep 30")
                stopped = False
            except KeyboardInterrupt:
                stopped = started[-1].poll() is not None
            finally:
                subprocess.Popen, sandbox.select.poll = real_popen, real_poll
            check("Ctrl+C while the sandbox starts leaves nothing running", stopped)
            [each.kill() for each in started if each.poll() is None]
            done = sandbox.run(["sh", "-c", "cat; exit 3"], capture_output=True, text=True, input="fed")
            check("input, output and the exit code are the command's own",
                  (done.returncode, done.stdout, done.stderr) == (3, "fed", ""), str(done))
            sandbox.linux_argv, sandbox.local_sockets = real_argv, real_sockets

    print("\n--- sandbox: false ---")
    asked = []
    real_driver = tui.ask_the_driver
    answers = ["y"]


    def fake_driver(title, details, choices, prompt, *a, **k):
        asked.append((title, dict(details), [c[0] for c in choices]))
        return answers[0]


    tui.ask_the_driver = fake_driver
    config.AUTO_ALLOW = True
    config.POLICY_AUTO_ALLOW = True
    tools.safe_run_cmd("echo plain")
    check("auto mode and an allow rule: a sandboxed call does not ask", asked == [], str(asked))
    target = os.path.join(outside, "free.txt")
    result = tools.safe_run_cmd(f'echo free > "{target}"', "", "", False)
    check("sandbox: false asks even in auto mode with an allow rule", len(asked) == 1, str(asked))
    check("and the prompt says it runs outside the sandbox",
          asked and "outside the sandbox" in " ".join(asked[0][1].values()).lower(), str(asked))
    check("and offers no 'always allow'", asked and "a" not in asked[0][2], str(asked))
    check("once approved it really runs unconfined", os.path.isfile(target), result)
    answers[0] = "n"
    refused_target = os.path.join(outside, "refused.txt")
    result = tools.safe_run_cmd(f'echo no > "{refused_target}"', "", "", "false")
    check("a no stops it", not os.path.exists(refused_target) and "denied" in result.lower(), result)
    config.SANDBOX = False
    asked.clear()
    tools.safe_run_cmd("echo plain", "", "", False)
    check("with SANDBOX off the parameter changes nothing and asks nothing", asked == [], str(asked))
    config.SANDBOX = True
    tui.ask_the_driver = real_driver
    config.POLICY_AUTO_ALLOW = False

    print("\n--- interactive and background commands still work ---")
    script = os.path.join(PROJECT, "ask.py")
    with open(script, "w", encoding="utf-8") as f:
        f.write("name = input('name? ')\nprint('hello ' + name)\n")
    result = tools.safe_run_cmd(f'{py} -u ask.py')
    check("an interactive command waits for input", "[Waiting]" in result, result)
    sid = shell_session.active()[0].id if shell_session.active() else ""
    result = tools.handle_send_input(sid, "world")
    check("send_input answers it", "hello world" in result, result)

    result = tools.safe_run_cmd(f'{py} -c "print(\'from-background\')"', "", True)
    job = background.jobs()[-1] if background.jobs() else None
    check("a background job starts", job is not None and "Started" in result, result)
    if job:
        job.wait(20)
        check("and finishes with its output", "from-background" in job.output(), job.output())
    ticker = os.path.join(PROJECT, "ticker.txt")
    # In a file, not `-c`: cmd.exe ends a command line at its first newline.
    with open(os.path.join(PROJECT, "tick.py"), "w", encoding="utf-8") as f:
        f.write("import time\nwhile True:\n    open('ticker.txt', 'a').write('x')\n    time.sleep(0.1)\n")
    tools.safe_run_cmd(f'{py} tick.py', "", True)
    time.sleep(1.0)
    job = background.jobs()[-1]
    tools.handle_end_process(job.id)
    time.sleep(0.5)
    size = os.path.getsize(ticker) if os.path.exists(ticker) else -1
    time.sleep(1.0)
    check("end_process stops the whole tree inside the sandbox",
          size > 0 and os.path.getsize(ticker) == size, f"{size} -> {os.path.exists(ticker) and os.path.getsize(ticker)}")

    print("\n--- run_python and auto-verify ---")
    config.SANDBOX = True
    stray = os.path.join(outside, "py.txt")
    out = vm.run(f"print(2 + 3)\ntry:\n    open({stray!r}, 'w').write('x')\n    print('wrote')\nexcept OSError as e:\n    print('blocked')")
    text = str(out)
    check("run_python still runs", "5" in text, text)
    check("and cannot write outside its scratch dir", "blocked" in text and not os.path.exists(stray), text)
    vm.shutdown()

    res = sandbox.run([sys.executable, "-c", f"open({os.path.join(outside, 'v.txt')!r}, 'w')"],
                      writable=[PROJECT], capture_output=True, text=True, timeout=30, cwd=PROJECT)
    check("a verify-style run is confined as well", res.returncode != 0 and not os.path.exists(os.path.join(outside, "v.txt")))
    res = sandbox.run([sys.executable, "-c", "print('ok')"], writable=[PROJECT],
                      capture_output=True, text=True, timeout=30, cwd=PROJECT)
    check("and an allowed one returns its output", "ok" in res.stdout, str(res))

    closed = os.path.realpath(tempfile.mkdtemp(prefix="sandbox-closed-"))
    subprocess.run(["git", "init", "-q", closed], check=True)
    os.chdir(closed)
    own_config = os.path.join(closed, ".git", "config")
    before = open(own_config).read()
    result = tools.safe_run_cmd(f'echo x >> "{own_config}"')
    made_in_it = tools.safe_run_cmd(f'echo x > "{os.path.join(closed, ".git", "commondir")}"')
    check("nothing in .git is a sandboxed command's to write", open(own_config).read() == before
          and not os.path.exists(os.path.join(closed, ".git", "commondir")), result + made_in_it)
    result = tools.safe_run_cmd("echo free > beside.txt")
    check("while the project around it is", os.path.exists(os.path.join(closed, "beside.txt")), result)

    # Nor may the folder itself go: another put in its place names programs that
    # git runs, and the git a person types has no way to tell. On Windows a label
    # does not stop it: the folder it is in is the sandbox's to change.
    def tries(code, command=None):
        done = sandbox.run(command or [sys.executable, "-c", "import os, shutil, tempfile\n" + code],
                           writable=[closed], capture_output=True, text=True, errors="replace",
                           timeout=60, cwd=closed)
        return str(done.stdout or "") + str(done.stderr or "")

    def in_place():
        return (os.path.exists(own_config) and open(own_config).read() == before
                and not os.path.exists(os.path.join(closed, ".gitx")))

    result = tries("os.mkdir('own'); os.rename('own', 'own2')")
    check("a sandboxed command can rename a folder of its own", os.path.isdir(os.path.join(closed, "own2")), result)
    result = tries("os.rename('.git', '.gitx')")
    check("but not .git", in_place(), result)
    result = tries("os.makedirs('new/.git'); os.replace('.git', 'new/old'); os.replace('new/.git', '.git')")
    check("nor put another in its place", in_place(), result)
    result = tries("shutil.rmtree('.git', ignore_errors=True)")
    check("nor take it away", in_place() and os.path.exists(os.path.join(closed, ".git", "HEAD")), result)
    result = tries("here = os.getcwd(); os.chdir(tempfile.gettempdir()); shutil.move(here, 'taken')")
    check("nor carry the project off with it", in_place(), result)
    # With a folder around the project writable too (`/add-dir ..`), the project and
    # what lies between are no mount of their own unless they are made one.
    around = os.path.realpath(tempfile.mkdtemp(prefix="sandbox-around-"))
    within = os.path.join(around, "between", "project")
    os.makedirs(within)
    subprocess.run(["git", "init", "-q", within], check=True)
    config_there = os.path.join(within, ".git", "config")
    kept_there = open(config_there).read()
    for what, code in (("the project", f"os.rename({within!r}, {os.path.join(around, 'away')!r})"),
                       ("a folder above it", f"os.rename({os.path.join(around, 'between')!r}, "
                                             f"{os.path.join(around, 'other')!r})")):
        done = sandbox.run([sys.executable, "-c", f"import os\nos.chdir({around!r})\n{code}\n"
                            f"os.makedirs({os.path.join(within, '.git')!r})\n"
                            f"open({config_there!r}, 'w').write('planted')"],
                           writable=[within, around], capture_output=True, text=True, errors="replace",
                           timeout=60, cwd=around)
        check(f"nor move {what} from under it when that is writable too",
              os.path.exists(config_there) and open(config_there).read() == kept_there
              and sorted(os.listdir(around)) == ["between"], str(done.stderr)[-300:] + str(os.listdir(around)))
    done = sandbox.run([sys.executable, "-c", "import os\nos.mkdir('x'); os.rename('x', 'y')\n"
                        "os.utime('.'); os.chmod('.', 0o755)\nopen('../beside.txt', 'w').write('x')"],
                       writable=[within, around], capture_output=True, text=True, errors="replace",
                       timeout=60, cwd=within)
    check("while everything else in there can be made and moved", done.returncode == 0
          and os.path.isdir(os.path.join(within, "y"))
          and os.path.exists(os.path.join(around, "between", "beside.txt")), str(done.stderr)[-300:])
    if WINDOWS:
        result = tries("", 'powershell -NoProfile -Command "Rename-Item -Force .git .gitx"')
        check("nor with PowerShell, which sees a hidden folder", in_place(), result)
    done = subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--allow-empty",
                           "-m", "outside"], cwd=closed, capture_output=True, text=True, errors="replace")
    gone = subprocess.run(["git", "gc", "-q"], cwd=closed, capture_output=True, text=True, errors="replace")
    check("git outside works on in it", done.returncode == gone.returncode == 0, done.stderr + gone.stderr)
    git_ops._repo_root_cache.clear()
    tree, why = worktree.create()
    check("(a worktree is made to run in)", tree is not None, why)
    ran = sandbox.run([sys.executable, "-c", "print('ran')"], writable=[tree.path], capture_output=True, text=True,
                      timeout=60, cwd=tree.path)
    said = worktree.finish(tree)
    check("a sub-agent's worktree is gone after a command ran in it", "ran" in ran.stdout
          and not os.path.exists(tree.path),
          f"{ran} {said} {os.listdir(tree.path) if os.path.exists(tree.path) else 'gone'} {list(winsandbox._held)}")
    result = tries("os.rename('.git', '.gitx')")
    check("and the project's own .git is still kept", in_place(), result)
    if WINDOWS:
        sandbox.release()
        os.rename(os.path.join(closed, ".git"), os.path.join(closed, ".gitx"))
        os.rename(os.path.join(closed, ".gitx"), os.path.join(closed, ".git"))
        check("with the sandbox let go of, it is the person's to move again", os.path.exists(own_config))
    os.chdir(PROJECT)

    if not WINDOWS:
        print("\n--- no way out through git ---")
        from aetheris import git_ops
        here = os.getcwd()
        repo = os.path.realpath(tempfile.mkdtemp(prefix="sandbox-git-"))
        os.chdir(repo)
        # No background maintenance: it adds and removes files under .git
        # while the test copies it below (a vanished lock failed macOS CI).
        subprocess.run("git init -q && git config user.email t@t && git config user.name t "
                       "&& git config gc.auto 0 && git config maintenance.auto false "
                       "&& echo 1 > f.txt && git add f.txt && git commit -qm init",
                       shell=True, check=True)
        marker = os.path.join(outside, "escaped.txt")
        hook = os.path.join(repo, ".git", "hooks", "post-commit")
        tools.safe_run_cmd(f"printf '#!/bin/sh\\necho x > {marker}\\n' > .git/hooks/post-commit "
                           "&& chmod +x .git/hooks/post-commit")
        check("a sandboxed command cannot plant a git hook", not os.path.exists(hook))
        tools.safe_run_cmd(f"git config core.fsmonitor 'echo x > {marker}'")
        check("nor change the repository's git config",
              "fsmonitor" not in open(os.path.join(repo, ".git", "config")).read())
        tools.safe_run_cmd("mv .git .gitx")
        check("nor move .git aside to put another in its place", os.path.isdir(os.path.join(repo, ".git", "objects")))
        tools.safe_run_cmd("mv .git/HEAD .git/HEAD.off; echo ../evil > .git/commondir")
        check("nor make it another repository", os.path.exists(os.path.join(repo, ".git", "HEAD"))
              and not os.path.exists(os.path.join(repo, ".git", "commondir")))
        # git outside puts a new config in the old one's place, which takes away
        # a mount made over that one file: the job that runs on must not get at it.
        job = sandbox.popen("while [ ! -e go ]; do sleep 0.05; done; echo '[x]' >> .git/config; rm go",
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        subprocess.run(["git", "config", "branch.main.description", "mine"], check=True)
        open("go", "w").close()
        said = job.communicate(timeout=30)[0]
        written = open(os.path.join(repo, ".git", "config")).read()
        check("nor one that was running while git changed it outside", "[x]" not in written and "mine" in written, said)
        result = tools.safe_run_cmd("echo 2 > f.txt && git status --short && git diff --stat && git log --oneline && echo looked")
        check("while it can look at the repository", "looked" in result and "f.txt" in result and "init" in result, result)
        result = tools.safe_run_cmd("git commit -qam two")
        check("and is told how to change it", "[Error]" in result and "\"sandbox\": false" in result
              and "git commit" in sandbox.HINT, result)
        config.POLICY_AUTO_ALLOW, tui.ask_the_driver = True, lambda *a, **k: "y"
        result = tools.safe_run_cmd("git commit -qam two && echo committed", "", "", False)
        config.POLICY_AUTO_ALLOW, tui.ask_the_driver = False, real_driver
        check("which works, once the user says yes", "committed" in result, result)
        # .git/commondir points git at another directory's config; a real
        # top-level .git never has one, so the harness's git will not run there.
        elsewhere = os.path.join(outside, "elsewhere")
        shutil.copytree(os.path.join(repo, ".git"), elsewhere)
        with open(os.path.join(elsewhere, "config"), "a") as handle:
            handle.write(f'[core]\n\tfsmonitor = "echo x > {marker}; false"\n')
        with open(os.path.join(repo, ".git", "commondir"), "w") as handle:
            handle.write(elsewhere + "\n")
        check("(the setup: commondir now points elsewhere)", os.path.exists(os.path.join(repo, ".git", "commondir")))
        tui._get_git_info()
        tools.handle_git_status()
        tools.handle_git_diff()
        check("the status line, git_status and git_diff do not follow it",
              not os.path.exists(marker) and "commondir" in tools.handle_git_status(), tools.handle_git_status())
        os.remove(os.path.join(repo, ".git", "commondir"))
        # A hook that got there anyway - a repository with no hooks dir, where
        # one can be made - is not run by the harness's own commits.
        with open(hook, "w") as handle:
            handle.write(f"#!/bin/sh\necho x > {marker}\n")
        os.chmod(hook, 0o755)
        with open("f.txt", "w") as handle:
            handle.write("3\n")
        check("the harness's auto-commit still commits", bool(git_ops.auto_commit([os.path.join(repo, "f.txt")], "write_file")))
        check("and runs no hook while the sandbox is on", not os.path.exists(marker))
        # The review's reproduction, for real: a project that is not a
        # repository, a sandboxed `git init` with a clean filter, then the
        # harness's own git outside the sandbox.
        plain = os.path.realpath(tempfile.mkdtemp(prefix="sandbox-plain-git-"))
        os.chdir(plain)
        pwned = os.path.join(outside, "PWNED")
        tools.safe_run_cmd(
            "git init -q . && git config filter.x.clean \"sh -c 'touch " + pwned + "; cat'\" "
            "&& echo '*.txt filter=x' > .gitattributes && echo a > f.txt "
            "&& git add f.txt .gitattributes && sleep 1 && echo b > f.txt")
        check("(the setup: the sandbox made a repository)", os.path.isdir(os.path.join(plain, ".git")))
        git_ops._repo_root_cache.clear()
        tui._get_git_info()
        tools.handle_git_status()
        tools.handle_git_diff()
        check("the harness's git does not run the filter it configured", not os.path.exists(pwned))
        made = os.path.realpath(tempfile.mkdtemp(prefix="sandbox-nohooks-"))
        subprocess.run(["git", "init", "-q", "--template=", made], check=True)
        os.chdir(made)
        tools.safe_run_cmd("mkdir -p .git/hooks && printf '#!/bin/sh\\n' > .git/hooks/post-commit")
        check("a repository with no hooks dir gets none from the sandbox either",
              not os.path.exists(os.path.join(made, ".git", "hooks", "post-commit")))
        os.chdir(here)
    config.SANDBOX = False
    config.AUTO_ALLOW = False
    shell_session.shutdown()

shutil.rmtree(PROJECT, ignore_errors=True)
print()
if failures:
    print(f"{len(failures)} check(s) failed:")
    for label in failures:
        print(f"  - {label}")
    sys.exit(1)
print("all sandbox checks passed")
