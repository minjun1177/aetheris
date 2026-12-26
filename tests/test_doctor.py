"""`/doctor`: one screen saying what is wrong with this install and how to fix it.

Every check is a function returning lines; a check that throws becomes a
`fail` line instead of taking the screen down with it. Nothing here reaches
the network: the provider probe is off and the version check reads only the
saved daily result.
"""
import atexit
import json
import os
import shutil
import sys
import tempfile
import time
tempfile.tempdir = tempfile.mkdtemp(prefix="doctor-run-")  # every temp path below lands here
atexit.register(shutil.rmtree, tempfile.tempdir, ignore_errors=True)

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
HOME = tempfile.mkdtemp(prefix="doctor-home-")
os.environ["AETHERIS_HOME"] = HOME
from aetheris import config  # noqa: E402

config.SAVE_CHAT_HISTORY = False
config.CHANNEL_ENABLED = False

from aetheris import doctor, hooks, update  # noqa: E402

failures = []


def check(label, ok, extra=""):
    if not ok:
        failures.append(label)
    print(f"  [{'ok  ' if ok else 'FAIL'}] {label}{f'  {extra}' if extra else ''}")


# A fresh daily check on disk, so the version line never asks PyPI.
os.makedirs(os.path.dirname(update.STATE_FILE), exist_ok=True)
with open(update.STATE_FILE, "w", encoding="utf-8") as handle:
    json.dump({"checked": time.time(), "latest": "999.0.0"}, handle)

lines = doctor.checks(probe_provider=False)
check("there are lines", len(lines) >= 5, str(len(lines)))
check("every line has a known status", all(line.status in ("ok", "warn", "fail") for line in lines))
check("a newer release on PyPI is a warn with /update",
      any(line.name == "version" and line.status == "warn" and "/update" in line.fix
          for line in lines), repr([line for line in lines if line.name == "version"]))

check("the provider line is a real answer, not a check that crashed",
      any(line.name == "provider" and "this check itself failed" not in line.fix
          for line in lines), repr([line for line in lines if line.name == "provider"]))

from aetheris import config as _config, providers as _providers   # noqa: E402
_config.SETTINGS_PROBLEMS.append("settings.json cannot be read (x)")
was, _providers.file_problem = _providers.file_problem, "providers.json cannot be read"
said = [line.detail for line in doctor._config_files() if line.status == "fail"]
fixes = [line.fix for line in doctor._config_files() if "cannot be read" in line.detail]
_config.SETTINGS_PROBLEMS.pop()
_providers.file_problem = was
check("with a fix for a file, not for an entry in it", fixes == ["mend the file"] * 2, str(fixes))
check("a broken settings or providers file is in the report too",
      any("settings.json" in detail for detail in said)
      and any("providers.json" in detail for detail in said), str(said))
doctor.CHECKS.append(lambda: 1 / 0)
try:
    broken = doctor.checks(probe_provider=False)
finally:
    doctor.CHECKS.pop()
check("a broken check is a fail line, not a crash",
      any(line.status == "fail" and "ZeroDivisionError" in line.detail for line in broken))

hooks.errors.append("/x/.hooks.json: cannot be read")
try:
    lines = doctor.checks(probe_provider=False)
finally:
    hooks.errors.pop()
check("a config file that will not read is reported",
      any(line.status == "fail" and ".hooks.json" in line.detail for line in lines))

real_which = shutil.which
shutil.which = lambda name, *a, **k: None if name == "git" else real_which(name, *a, **k)
try:
    lines = doctor.checks(probe_provider=False)
finally:
    shutil.which = real_which
check("missing git is reported with a fix",
      any(line.name == "git" and line.status != "ok" and line.fix for line in lines))

print("\n--- the network paths ---")
import threading  # noqa: E402
from aetheris import providers  # noqa: E402


class Stalled:
    name, label, model = "fake", "Fake", "m"

    def ready(self):
        return ""

    def list_models(self):
        time.sleep(30)


class Refusing(Stalled):
    def list_models(self):
        raise ConnectionError("refused")


real_current, real_timeout = providers.current, doctor.PROBE_TIMEOUT
doctor.PROBE_TIMEOUT = 0.3
doctor._probe = True
try:
    providers.current = Stalled
    started = time.monotonic()
    found = [line for line in doctor._provider() if line.name == "provider"]
    took = time.monotonic() - started
    check("a provider that never answers is a fail, on time",
          found and found[0].status == "fail" and took < 2, f"{found} {took:.1f}s")
    stuck = [t for t in threading.enumerate() if t.is_alive() and not t.daemon
             and t is not threading.main_thread()]
    check("and the stalled probe cannot hold the program open at exit", not stuck, repr(stuck))
    providers.current = Refusing
    found = doctor._provider()
    check("a provider that refuses is a fail with the reason",
          found[0].status == "fail" and "refused" in found[0].detail, repr(found))

    class Stopped:
        name, label, model = "ollama", "Ollama", "gemma4:e4b"

        def ready(self):
            return "Ollama is not running at http://localhost:11434"

    providers.current = Stopped
    found = doctor._provider()
    check("a stopped Ollama is told to start it, not to /connect",
          "ollama serve" in found[0].fix, repr(found))
finally:
    providers.current, doctor.PROBE_TIMEOUT = real_current, real_timeout

with open(update.STATE_FILE, "w", encoding="utf-8") as handle:
    json.dump({"checked": 0, "latest": ""}, handle)
real_latest = update.latest
update.latest = lambda timeout=0: (_ for _ in ()).throw(OSError("no network"))
try:
    found = doctor._version()
finally:
    update.latest = real_latest
check("PyPI unreachable is a warning, not a crash",
      found[0].status == "warn" and "no network" in found[0].detail, repr(found))
with open(update.STATE_FILE, "w", encoding="utf-8") as handle:
    json.dump({"checked": time.time(), "latest": ""}, handle)
found = doctor._version()
check("a newest version not known yet is not called the newest",
      "is the newest" not in found[0].detail, repr(found))


class _Terminal:
    def isatty(self):
        return True


# `/doctor` runs with its output held for the viewer (`_paged_output`), so
# `sys.stdout` is a StringIO then: it used to report a real terminal as piped.
import contextlib  # noqa: E402
import io  # noqa: E402
real_stdout = sys.__stdout__
sys.__stdout__ = _Terminal()
try:
    with contextlib.redirect_stdout(io.StringIO()):
        terminal = doctor._terminal()
finally:
    sys.__stdout__ = real_stdout
check("a terminal is a terminal while /doctor's output is held for the viewer",
      terminal[0].detail.startswith("a terminal"), repr(terminal))

shown = doctor.render(lines)
check("render shows each name and every fix",
      all(line.name in shown for line in lines)
      and all(line.fix in shown for line in lines if line.status != "ok" and line.fix))

print()
if failures:
    print(f"{len(failures)} FAILURE(S): {failures}")
    sys.exit(1)
print("doctor checks passed")
