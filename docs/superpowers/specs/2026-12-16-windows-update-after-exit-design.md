# Windows `/update` finishes after Aetheris exits - design (short)

## Intent

On Windows `/update` renames the running `Scripts\aetheris.exe` aside before
pip runs (`update.move_launchers_aside`). On at least one machine the rename
itself fails with `[WinError 32]` (another process holds the file - the
launcher or a scanner; not confirmed), and `/update` ends with "quit and run
it from a new terminal". The person wants `/update` to work on Windows.

## Approaches

| | How | Trade-off |
| :--- | :--- | :--- |
| **A. Finish after exit** | When the rename fails, start a detached helper that waits for this session's launcher to exit, then runs the same pip command in its own window | Works whatever holds the file; the update lands after quitting |
| B. Retry the rename | Retry a few times in case a scanner lets go | Cheap, but does not help when the launcher itself holds it |
| C. As today | Print the command to run by hand | No change |

**Proposed: A** (the builder's call, put to the person for approval),
keeping today's rename as the first try (it updates in place when it works).
B is folded in as a short retry before A; C is the problem being fixed.

## Design

- Rename fails → retry briefly (B) → still failing: ask "Update when Aetheris
  exits? (Y/n)". Yes: start the helper and say "Quit Aetheris; the update
  runs in a new window".
- The helper is `sys.executable -I` (the interpreter, never the launcher, so
  it holds nothing in Scripts) with a small script: wait for the launcher's
  process id (this process's parent) to end, run the pip command, show its
  output, and on failure leave the window open with the command to retry.
  It starts detached in a new console, cwd the Aetheris home (as `/update`
  already uses, away from a project's `pip.py`).
- Another Aetheris still running makes pip fail in that window; the failure
  text names it.
- `sweep_old_launchers` is unchanged.

## Left to the builder

The helper's exact form (inline `-c` or a file under the home), and tests
that fake the rename failure and assert the helper's command line without
spawning it. Windows CI runs the suite; the real WinError 32 path is checked
by hand on Windows.
