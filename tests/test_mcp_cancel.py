"""Ctrl+C while MCP servers connect gives up on them at once.

A server that never answers `initialize` used to hold the start-up (and
`/mcp reload`) for its whole startup timeout, and Ctrl+C did not help: the
thread pool's exit waited for it anyway. Here the Ctrl+C is simulated with
`_thread.interrupt_main()` against a server that only sleeps.
"""
import _thread
import json
import os
import shutil
import sys
import tempfile
import threading
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
from aetheris import paths

HOME = tempfile.mkdtemp(prefix="mcpcancel-home-")
os.environ[paths.ENV_VAR] = HOME

from aetheris import config          # noqa: E402
config.SAVE_CHAT_HISTORY = False
config.MCP_ENABLED = True
config.CLAUDE_COMPAT = False
config.MCP_STARTUP_TIMEOUT = 30

from aetheris import mcp_client          # noqa: E402

failures = []


def check(label, ok, extra=""):
    if not ok:
        failures.append(label)
    print(f"  [{'ok  ' if ok else 'FAIL'}] {label}{f'  {extra}' if extra else ''}")


silent = {"command": sys.executable, "args": ["-c", "import time; time.sleep(60)"]}
with open(mcp_client.USER_CONFIG_FILE, "w", encoding="utf-8") as f:
    json.dump({"mcpServers": {"sleepy": silent, "sleepier": silent}}, f)

cwd = os.getcwd()
os.chdir(HOME)          # no project .mcp.json from the checkout
try:
    print("\n--- Ctrl+C during connect_all ---")
    mcp_client.load_servers(force=True)
    threading.Timer(0.5, _thread.interrupt_main).start()
    start = time.monotonic()
    try:
        up = mcp_client.connect_all()
        raised = False
    except KeyboardInterrupt:
        raised = True
    took = time.monotonic() - start
    check("returns well before the 30s startup timeout", took < 5, f"{took:.1f}s")
    check("the Ctrl+C is consumed, not raised to the caller", not raised)
    check("nothing came up", up == [])
    states = {s.name: (s.state, s.error) for s in mcp_client.all_servers()}
    check("both servers are failed, saying they were cancelled",
          all(st == "failed" and "cancelled" in err for st, err in states.values()), str(states))

    for _ in range(100):        # the cancelled ones are closed by their own threads
        if all(s.transport is None for s in mcp_client.all_servers()):
            break
        time.sleep(0.1)
    check("their processes are closed in the background",
          all(s.transport is None for s in mcp_client.all_servers()))

    # POSIX only: on Windows os.kill(SIGINT) ends the process instead.
    if os.name != "nt":
        print("\n--- a real SIGINT, with a handler that only takes note ---")
        # As asyncio's and the app's own do: neither raises into a blocking wait.
        import signal
        noted = []
        before = signal.signal(signal.SIGINT, lambda *_: noted.append(1))
        try:
            mcp_client.load_servers(force=True)
            threading.Timer(0.5, os.kill, (os.getpid(), signal.SIGINT)).start()
            start = time.monotonic()
            mcp_client.connect_all()
            took = time.monotonic() - start
        finally:
            restored = signal.getsignal(signal.SIGINT)
            signal.signal(signal.SIGINT, before)
        check("the press still cancels the connect", took < 5, f"{took:.1f}s")
        check("and the old handler is back afterwards", restored is not signal.default_int_handler
              and not noted)
        for _ in range(100):
            if all(s.transport is None for s in mcp_client.all_servers()):
                break
            time.sleep(0.1)

    print("\n--- Ctrl+C during a single reconnect ---")
    threading.Timer(0.5, _thread.interrupt_main).start()
    start = time.monotonic()
    touched = mcp_client.reconnect("sleepy")
    took = time.monotonic() - start
    check("one server gives up just as fast", took < 5, f"{took:.1f}s")
    check("and is failed with the retry hint",
          touched and touched[0].state == "failed" and "/mcp connect sleepy" in touched[0].error,
          touched and touched[0].error)
    for _ in range(50):         # its connecting thread closes it, in the background
        if touched[0].transport is None:
            break
        time.sleep(0.1)
    check("its process is gone soon after", touched[0].transport is None)

    print("\n--- one attempt never touches the next ---")
    server = mcp_client.MCPServer("x", {"command": "nothing"})

    class Fake:
        closed = False

        def close(self):
            self.closed = True

    old, new = Fake(), Fake()
    server.transport = new
    server._drop(old)
    check("a cancelled attempt's cleanup leaves the new transport in place",
          server.transport is new and old.closed and not new.closed)
    server.state = "connected"
    server.cancel()
    check("a cancel that loses the race to a finished connect changes nothing",
          server.state == "connected" and server.transport is new)
    sse = mcp_client.SSETransport({"url": "http://127.0.0.1:9/sse"})
    sse.close()
    check("closing an SSE transport wakes a start() waiting for its endpoint",
          sse._endpoint_ready.is_set())
    seen = []
    mcp_client._connect_cancellable([server], lambda s, a: seen.append(threading.current_thread().daemon))
    check("connects run on daemon threads, so none holds the program open at exit", seen == [True])
    waiting = mcp_client.MCPServer("late", {"command": "nothing"})
    attempt = waiting.reserve()         # numbered, its thread not yet running
    waiting.cancel()
    check("a Ctrl+C before the thread began gives up on it as well",
          waiting.connect(attempt) is False and waiting.state == "failed"
          and "cancelled" in waiting.error, (waiting.state, waiting.error))
    check("and a retry after it is a new attempt that runs",
          waiting.connect() is False and "cancelled" not in waiting.error, waiting.error)
finally:
    mcp_client.shutdown()
    os.chdir(cwd)
    shutil.rmtree(HOME, ignore_errors=True)

print()
if failures:
    print(f"{len(failures)} FAILURE(S): {failures}")
    sys.exit(1)
print("mcp cancel checks passed")
