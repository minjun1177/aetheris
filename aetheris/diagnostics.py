"""Linter diagnostics for one file, right after a tool wrote it.

Auto-verify (verify.py) runs the whole suite once the turn's calls are done.
That is the real check, but it is slow and it says "test_x failed" - three
steps away from the line that caused it. A linter on the one file just written
costs a fraction of a second and names the line, so the model can fix an
undefined name or a syntax error in the very next call, before it builds on it.

Only a linter that is installed is run; Python files fall back to a syntax
check with the running interpreter, which is always there. Nothing here
raises - a linter that will not start is a project without one.
"""

import os
import re
import subprocess
import sys

from aetheris import config
from aetheris import paths

# A syntax check that leaves no `__pycache__` behind in the person's project.
_SYNTAX = "import sys; compile(open(sys.argv[1], 'rb').read(), sys.argv[1], 'exec')"

# Per suffix, the first command whose program is installed wins. `{path}` is
# the file. Exit code 0 means clean for all of them.
LINTERS = {
    ".py": (
        ("ruff", "check", "--output-format=concise", "--no-fix", "--quiet", "{path}"),
        ("pyright", "{path}"),
        # `-I`: `-c` puts the file's folder first on `sys.path`, so a
        # `linecache.py` there (imported by `-c` on 3.13) would run unasked.
        (sys.executable, "-I", "-c", _SYNTAX, "{path}"),
    ),
}

_ANSI = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")


def _command(path: str) -> list | None:
    for argv in LINTERS.get(os.path.splitext(path)[1].lower(), ()):
        if paths.which(argv[0]):
            return [a.replace("{path}", path) for a in argv]
    return None


def check(paths: list) -> str:
    """Diagnostics for `paths`, as text for the model; "" when all are clean."""
    if not config.LINT_ON_EDIT:
        return ""
    found = []
    for path in paths:
        if not os.path.isfile(path):
            continue
        # Whole: the linter runs in the file's own folder, where a path relative
        # to the project names nothing.
        shown, path = path, os.path.abspath(path)
        argv = _command(path)
        if argv is None:
            continue
        try:
            # As auto-verify runs: in the sandbox when it is on, and without the
            # provider keys - the linter reads files the model just wrote.
            from aetheris import providers, sandbox
            done = sandbox.run(argv, capture_output=True, text=True,
                               errors="replace", stdin=subprocess.DEVNULL,
                               timeout=max(1, int(config.LINT_TIMEOUT)),
                               env=providers.child_environment(),
                               cwd=os.path.dirname(os.path.abspath(path)) or None)
        except (OSError, subprocess.TimeoutExpired):
            continue                    # sandbox.Unavailable among them: no lint, no bare run
        if done.returncode == 0:
            continue
        text = _ANSI.sub("", (done.stdout + done.stderr)).strip()
        if text:
            found.append(f"{os.path.basename(argv[0])} on {shown}:\n{text}")
    if not found:
        return ""
    text = "\n\n".join(found)
    limit = max(200, int(config.LINT_OUTPUT_CHARS))
    if len(text) > limit:
        text = text[:limit] + "\n...[more diagnostics cut]"
    return ("[Diagnostics] The file was written, and a linter reports problems "
            "in it. Fix them before going on:\n" + text)
