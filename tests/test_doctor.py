"""`/doctor`: one screen saying what is wrong with this install and how to fix it.

Every check is a function returning lines; a check that throws becomes a
`fail` line instead of taking the screen down with it. Nothing here reaches
the network: the provider probe is off and the version check reads only the
saved daily result.
"""
import json
import os
import shutil
import sys
import tempfile
import time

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

shown = doctor.render(lines)
check("render shows each name and every fix",
      all(line.name in shown for line in lines)
      and all(line.fix in shown for line in lines if line.status != "ok" and line.fix))

print()
if failures:
    print(f"{len(failures)} FAILURE(S): {failures}")
    sys.exit(1)
print("doctor checks passed")
