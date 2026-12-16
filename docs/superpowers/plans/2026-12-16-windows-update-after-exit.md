# Windows `/update` After Exit Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** When Windows will not let the running `aetheris.exe` be renamed, `/update` offers to finish the upgrade in a new window once Aetheris exits.

**Architecture:** `update.run` keeps today's rename-first path. On failure it retries briefly, then asks; yes starts a detached helper (`sys.executable -I -c AFTER_EXIT`) that waits for this process to end, renames the launcher aside itself, and runs the pip command.

**Tech Stack:** Python stdlib (`subprocess`, `ctypes` on Windows only).

**Spec:** `docs/superpowers/specs/2026-12-16-windows-update-after-exit-design.md`

## Global Constraints

- The helper is the interpreter (`sys.executable`), never the launcher, run with `-I`; cwd is `paths.ensure_home()`.
- Detached in a new console on Windows (`subprocess.CREATE_NEW_CONSOLE`); nothing is installed without the person's yes.
- Tests run on Linux and Windows CI: the helper script must run on both (only the wait differs).

## Review Focus

- The person answers "n" to "update when Aetheris exits?" → nothing started, the manual command shown (as today).
- The helper's wait target is already gone (Aetheris exited fast) → it proceeds at once, does not hang.
- pip fails in the helper → the launcher is put back, the window stays open with the retry command.
- The launcher is still held after exit (another Aetheris running) → the helper gives up renaming after its deadline and says why, leaving Scripts unchanged.
- A path with spaces in Scripts or the home → passed as argv, never through a shell.

---

### Task 1: The after-exit helper script

**Files:**
- Modify: `aetheris/update.py` (new section after `sweep_old_launchers`)
- Test: `tests/test_update.py` (new section "/update on Windows: after exit")

**Interfaces:**
- Produces: `AFTER_EXIT: str` - Python source run as `python -I -c AFTER_EXIT <pid> <scripts_dir> <command-json>`; exit 0 on success, 1 on failure. `AFTER_EXIT_WAIT = 30` seconds it keeps trying to rename the launcher.

- [ ] **Step 1: Write the failing tests** - run the script for real with `subprocess.run([sys.executable, "-I", "-c", update.AFTER_EXIT, pid, scripts, json.dumps(cmd)], input="\n", timeout=60)`:

```python
# pid of a process that has already ended
dead = subprocess.Popen([sys.executable, "-c", "pass"]); dead.wait()
write(launcher, "old")
ok_cmd = [sys.executable, "-c", f"open({launcher!r}, 'w').write('new')"]
done = run_helper(dead.pid, scripts, ok_cmd)
check("after exit: pip runs with the launcher out of the way and leaves the new one",
      done.returncode == 0 and read(launcher) == "new"
      and len([n for n in os.listdir(scripts) if n.endswith(update.OLD_SUFFIX)]) == 1)
write(launcher, "old"); sweep(scripts)
bad_cmd = [sys.executable, "-c", "import sys; sys.exit(3)"]
done = run_helper(dead.pid, scripts, bad_cmd)
check("after exit: a failed pip puts the launcher back and names the retry command",
      done.returncode == 1 and read(launcher) == "old"
      and "sys.exit(3)" in done.stdout)
```

- [ ] **Step 2: Run** `python tests/test_update.py` - expect FAIL (`AFTER_EXIT` missing).
- [ ] **Step 3: Implement `AFTER_EXIT`** - self-contained (imports only stdlib; it must not import `aetheris`, which pip is replacing): wait for `pid` (Windows: `OpenProcess(SYNCHRONIZE)` + `WaitForSingleObject(INFINITE)` via `ctypes`, a failed open means already gone; elsewhere poll `os.kill(pid, 0)` every 0.2 s); then try `os.replace(launcher, f"{launcher}.{os.getpid()}.old")` every 0.5 s up to `AFTER_EXIT_WAIT`, giving up with a message naming "another Aetheris may still be running"; run the command with output to the console; on non-zero put the launcher back if missing, print the command to retry, `input("Press Enter to close")`; on zero print "Aetheris updated." and `input(...)`. A missing launcher skips the rename.
- [ ] **Step 4: Run** `python tests/test_update.py` - expect PASS.
- [ ] **Step 5: Commit** - `feat(update): add helper that upgrades after Aetheris exits`

### Task 2: `/update` offers it when the rename fails

**Files:**
- Modify: `aetheris/update.py:235-290` (`run`)
- Modify: `docs/setup.md` or wherever `/update` is documented (grep `/update` in `docs/`), `CHANGELOG.md` Unreleased
- Test: `tests/test_update.py` (replace the "a launcher that will not move" case)

**Interfaces:**
- Consumes: `AFTER_EXIT`, `move_launchers_aside`, `_scripts_dir`.
- Produces: `start_after_exit(command: list, scripts_dir: str) -> None` - raises `OSError` if the helper cannot start. `RENAME_TRIES = 3`, `RENAME_PAUSE = 0.5`.

- [ ] **Step 1: Write the failing tests** (with `os.replace` raising `PermissionError(32, ...)` and `subprocess.Popen` replaced by a recorder):

```python
said = said_by(update.run, answers("y", "y"), True, scripts)
check("a launcher that will not move: offered after exit, helper started",
      ran == [] and len(popened) == 1 and popened[0]["args"][:3] == [sys.executable, "-I", "-c"]
      and popened[0]["args"][4] == scripts and "new window" in said, said)
check("the helper runs from the home, detached",
      popened[0]["cwd"] == paths.home()
      and popened[0]["creationflags"] == getattr(subprocess, "CREATE_NEW_CONSOLE", 0))
said = said_by(update.run, answers("y", "n"), True, scripts)
check("declined: nothing started, the command to run by hand is shown",
      len(popened) == 1 and "pip install --upgrade aetheris" in said, said)
popen_raises(OSError("no console"))
said = said_by(update.run, answers("y", "y"), True, scripts)
check("a helper that will not start: said so, with the command", "no console" in said
      and "pip install --upgrade aetheris" in said, said)
```

(`answers(*a)` returns successive answers; also assert `os.replace` was tried `RENAME_TRIES` times.)

- [ ] **Step 2: Run** - expect FAIL.
- [ ] **Step 3: Implement** - in `run`, retry `move_launchers_aside` `RENAME_TRIES` times `RENAME_PAUSE` apart; still failing: print the WinError line as today, ask `"Update when Aetheris exits? (Y/n) ›"`; yes → `start_after_exit(command, scripts_dir)` and print `"✓ Quit Aetheris - the update runs in a new window."`; no or `OSError` → today's manual-command lines. `start_after_exit` builds the argv `[sys.executable, "-I", "-c", AFTER_EXIT, str(os.getpid()), scripts_dir, json.dumps(command)]`, `Popen(..., cwd=paths.ensure_home(), creationflags=CREATE_NEW_CONSOLE on Windows, close_fds=True)`.
- [ ] **Step 4: Run** `python tests/test_update.py` and `python tests/test_docs.py` - expect PASS.
- [ ] **Step 5: Commit** - `fix(update): finish a Windows upgrade after exit when the launcher is held`

### Task 3: Check by hand on Windows

- [ ] **Step 1:** Not runnable here. Tell the person: on Windows with an older version installed, `/update` → if the rename fails, answer y, quit, and the new window should show pip upgrading and "Aetheris updated."
