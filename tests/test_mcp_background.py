"""A long MCP call moves to the background, and can be cancelled there.

Against `tests/fakes/slow_mcp.py`, a real stdio server whose one tool sleeps:
a quick call is its result; a slow one becomes a job whose end carries the
result, waited for past the server's own call timeout; stopping the job sends
the server `notifications/cancelled` for that request; and a server that dies
mid-call ends the job with an error rather than leaving it running.
"""
import json
import os
import sys
import tempfile
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
from aetheris import paths   # noqa: E402

HOME = tempfile.mkdtemp(prefix="mcpbg-home-")
os.environ[paths.ENV_VAR] = HOME

from aetheris import config          # noqa: E402
config.SAVE_CHAT_HISTORY = False
config.MCP_ENABLED = True
config.CLAUDE_COMPAT = False
config.MCP_TRUSTED_SERVERS = ["slow"]
config.AUTO_BACKGROUND_SECONDS = 1

from aetheris import background, mcp_client, tools          # noqa: E402

failures = []


def check(label, ok, extra=""):
    if not ok:
        failures.append(label)
    print(f"  [{'ok  ' if ok else 'FAIL'}] {label}{f'  {extra}' if extra else ''}")


def logged() -> list:
    try:
        with open(LOG, encoding="utf-8") as handle:
            return [json.loads(line) for line in handle if line.strip()]
    except FileNotFoundError:
        return []


LOG = os.path.join(HOME, "calls.jsonl")
spec = {"command": sys.executable,
        "args": [os.path.join(ROOT, "tests", "fakes", "slow_mcp.py"), "--log", LOG]}
with open(mcp_client.USER_CONFIG_FILE, "w", encoding="utf-8") as f:
    json.dump({"mcpServers": {"slow": spec}}, f)

cwd = os.getcwd()
os.chdir(HOME)          # no project .mcp.json from the checkout
try:
    mcp_client.load_servers(force=True)
    up = mcp_client.connect_all()
    check("the slow server is up", [s.name for s in up] == ["slow"], str(up))
    server = mcp_client.get_server("slow")

    print("\n--- quick and slow ---")
    check("a quick call is its result",
          tools.handle_mcp_tool_call("mcp__slow__wait", {"seconds": 0}).strip() == "waited 0")
    server.spec["timeout"] = 2          # shorter than the call: only the long wait sees it out
    said = tools.handle_mcp_tool_call("mcp__slow__wait", {"seconds": 3})
    job = background.jobs()[-1]
    check("a slow call moves to the background",
          said.startswith("[Background] 'mcp__slow__wait' is still running") and job.id in said,
          said)
    check("the job is named for the server and tool", job.command == "slow.wait", job.command)
    job.wait(10)
    check("once moved, it waits past the call timeout, and its end is the result",
          not job.running and job.output().strip() == "waited 3" and "failed" not in job.state(),
          f"{job.state()} {job.output()!r}")
    server.spec.pop("timeout")
    background.take_finished()

    print("\n--- stopped ---")
    tools.handle_mcp_tool_call("mcp__slow__wait", {"seconds": 30})
    job = background.jobs()[-1]
    background.stop(job.id)
    calls = [m for m in logged() if m.get("method") == "tools/call"]
    deadline = time.time() + 5
    while time.time() < deadline and not any(
            m.get("method") == "notifications/cancelled" for m in logged()):
        time.sleep(0.1)
    cancelled = [m for m in logged() if m.get("method") == "notifications/cancelled"]
    check("stopping the job tells the server which request to cancel",
          len(cancelled) == 1 and cancelled[0]["params"]["requestId"] == calls[-1]["id"],
          str(cancelled))
    check("and the job is over", not job.running, job.state())

    print("\n--- the server dies mid-call ---")
    tools.handle_mcp_tool_call("mcp__slow__wait", {"seconds": 30})
    job = background.jobs()[-1]
    server.transport.proc.kill()
    job.wait(10)
    check("the job ends with the error instead of waiting an hour",
          not job.running and job.output().startswith("[Error]") and "failed" in job.state(),
          f"{job.state()} {job.output()!r}")
finally:
    os.chdir(cwd)
    background.shutdown()
    for each in mcp_client.all_servers():
        each.close()

print()
if failures:
    print(f"{len(failures)} FAILURE(S): {failures}")
    sys.exit(1)
print("mcp background checks passed")
