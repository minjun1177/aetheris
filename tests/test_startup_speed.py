"""Nothing the person waits on at the prompt waits on the network.

- Start-up starts the MCP servers and moves on: `connect_all_in_background`
  returns at once, and the wait happens only when something needs their
  tools (`finish_startup`, which Ctrl+C still cuts short).
- `/connect `'s menu does not ask Ollama anything: it used to list the
  daemon's models on the prompt's own thread, freezing the typing for up to
  1.5s every 5s whenever the daemon was slow or away.
- The prompt runs its completers on a thread of their own, so a slow one
  (a big directory under `@`) can never freeze the typing either.
"""
import _thread
import atexit
import io
import json
import os
import shutil
import socket
import sys
import tempfile
import threading
import time
from contextlib import redirect_stdout

tempfile.tempdir = tempfile.mkdtemp(prefix="startup_speed-run-")
atexit.register(shutil.rmtree, tempfile.tempdir, ignore_errors=True)

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
HOME = tempfile.mkdtemp(prefix="startup-home-")
os.environ["AETHERIS_HOME"] = HOME

from aetheris import config          # noqa: E402
config.SAVE_CHAT_HISTORY = False
config.CHANNEL_ENABLED = False
config.MCP_ENABLED = True
config.CLAUDE_COMPAT = False
config.MCP_STARTUP_TIMEOUT = 30
config.MCP_TRUSTED_SERVERS = ["slowpoke", "crashy"]

from aetheris import app, mcp_client, providers, tui          # noqa: E402

failures = []


def check(label, ok, extra=""):
    if not ok:
        failures.append(label)
    print(f"  [{'ok  ' if ok else 'FAIL'}] {label}{f'  {extra}' if extra else ''}")


# Answers initialize after a delay, then empty lists: a server slow to start.
SLOW = ("import json, sys, time\n"
        "time.sleep(float(sys.argv[1]))\n"
        "for line in sys.stdin:\n"
        "    m = json.loads(line)\n"
        "    if 'id' not in m: continue\n"
        "    r = {'tools': [{'name': 'ping', 'inputSchema': {'type': 'object'}}]} "
        "if m['method'] == 'tools/list' else ({} if m['method'].endswith('/list') "
        "else {'serverInfo': {'name': 'slowpoke'}, 'capabilities': {'tools': {}}})\n"
        "    print(json.dumps({'jsonrpc': '2.0', 'id': m['id'], 'result': r}), flush=True)\n")


def configure(servers: dict) -> None:
    with open(mcp_client.USER_CONFIG_FILE, "w", encoding="utf-8") as f:
        json.dump({"mcpServers": servers}, f)
    mcp_client.load_servers(force=True)


cwd = os.getcwd()
os.chdir(HOME)          # no project .mcp.json from the checkout
try:
    print("\n--- MCP start-up does not hold the prompt ---")
    configure({"slowpoke": {"command": sys.executable, "args": ["-c", SLOW, "1.5"]},
               "crashy": {"command": sys.executable, "args": ["-c", "import sys; sys.exit(3)"]}})
    start = time.monotonic()
    mcp_client.connect_all_in_background()
    took = time.monotonic() - start
    check("starting the connects returns at once", took < 0.5, f"{took:.2f}s")
    check("and says a start-up is still to be waited for", mcp_client.startup_pending())
    from aetheris import sidebar
    rows = [text for _, text in sidebar._mcp_rows()]
    check("the sidebar says it is connecting, not that it was never started",
          "● slowpoke  connecting" in rows, rows)

    messages = [{"role": "system", "content": app._compose_system_prompt()}]
    check("the first prompt is built before the server is up",
          "slowpoke" not in messages[0]["content"])
    printed = io.StringIO()
    with redirect_stdout(printed):
        app._finish_mcp_startup(messages)
    slowpoke = mcp_client.get_server("slowpoke")
    check("finishing waits for it to connect", slowpoke.state == "connected",
          (slowpoke.state, slowpoke.error))
    check("and nothing is pending afterwards", not mcp_client.startup_pending())
    check("the system prompt is rebuilt with it", "slowpoke" in messages[0]["content"])
    check("a server that failed is reported then, as start-up used to",
          "crashy mcp:" in printed.getvalue(), printed.getvalue()[-200:])

    printed = io.StringIO()
    with redirect_stdout(printed):
        app._finish_mcp_startup(messages)
    check("a second finish does nothing and says nothing", printed.getvalue() == "",
          repr(printed.getvalue()))

    print("\n--- Ctrl+C while waiting for the start-up ---")
    configure({"slowpoke": {"command": sys.executable, "args": ["-c", SLOW, "60"]}})
    mcp_client.connect_all_in_background()
    threading.Timer(0.5, _thread.interrupt_main).start()
    start = time.monotonic()
    try:
        with redirect_stdout(io.StringIO()):
            app._finish_mcp_startup(messages)
        raised = False
    except KeyboardInterrupt:
        raised = True
    took = time.monotonic() - start
    check("gives up on the server well before its timeout", took < 5, f"{took:.1f}s")
    check("the Ctrl+C is consumed, not raised", not raised)
    slowpoke = mcp_client.get_server("slowpoke")
    check("the server is failed as cancelled",
          slowpoke.state == "failed" and "cancelled" in slowpoke.error,
          (slowpoke.state, slowpoke.error))
    check("and the start-up is no longer pending", not mcp_client.startup_pending())

    print("\n--- /connect's menu does not ask Ollama ---")
    # A daemon that takes connections and never answers: every request to it
    # waits out its whole timeout.
    mute = socket.socket()
    mute.bind(("127.0.0.1", 0))
    mute.listen(8)
    mute.settimeout(0.2)
    host = f"http://127.0.0.1:{mute.getsockname()[1]}"
    providers.settings_for("ollama")["base_url"] = host
    providers.settings_for("ollama")["model"] = "llama3"
    providers._ollama_installed.pop(host, None)
    start = time.monotonic()
    rows = tui.complete_command("/connect ")
    took = time.monotonic() - start
    try:
        mute.accept()[0].close()
        asked = True
    except socket.timeout:
        asked = False
    check("the menu is ready at once", took < 0.5, f"{took:.2f}s")
    check("and nothing connected to the daemon", not asked)
    check("ollama is still offered",
          any(insert == "/connect ollama" for insert, _, _ in rows), rows)

    # `/connect` alone: the provider list, the same question per row.
    from aetheris import connect
    shown = []
    real_choose = connect._choose
    providers._ollama_installed.pop(host, None)     # nothing heard yet, as at start-up
    connect._choose = lambda title, rows, render: (shown.extend(map(render, rows)), -1)[1]
    try:
        start = time.monotonic()
        connect._pick_provider()
        took = time.monotonic() - start
    finally:
        connect._choose = real_choose
    try:
        mute.accept()[0].close()
        asked = True
    except socket.timeout:
        asked = False
    check("the /connect provider list is drawn at once", took < 0.5, f"{took:.2f}s")
    check("without asking the daemon either", not asked)
    check("and lists every provider", len(shown) == len(providers.PROVIDERS), len(shown))

    # What an earlier, real check found is still shown.
    providers._ollama_installed[host] = (time.monotonic(), None)
    meta = {insert: meta for insert, _, meta in tui.complete_command("/connect ")}
    check("a daemon already known to be down is said to be down",
          "not running" in meta.get("/connect ollama", ""), meta.get("/connect ollama"))
    providers._ollama_installed[host] = (time.monotonic(), {"llama3:latest"})
    meta = {insert: meta for insert, _, meta in tui.complete_command("/connect ")}
    check("and one known to have the model is ready",
          meta.get("/connect ollama", "").startswith("ready"), meta.get("/connect ollama"))
    mute.close()

    print("\n--- one Ollama client per daemon and event loop ---")
    import asyncio
    sys.path.insert(0, os.path.join(ROOT, "tests"))
    from fakes.fake_ollama import FakeOllama, DEFAULT_MODEL
    with FakeOllama(default="Hello.") as fake:
        ollama_provider = providers.OllamaProvider({"base_url": fake.url, "model": DEFAULT_MODEL})

        async def two_replies():
            texts, clients = [], []
            for _ in range(2):
                clients.append(ollama_provider._client())
                parts = [event.get("text", "") async for event in ollama_provider.stream(
                    [{"role": "user", "content": "hi"}])]
                texts.append("".join(parts))
            return texts, clients

        first_texts, first_clients = asyncio.run(two_replies())
        check("two requests in one loop share a client (no new TLS setup and connection each)",
              first_clients[0] is first_clients[1])
        check("and both are answered", first_texts == ["Hello.", "Hello."], first_texts)
        second_texts, second_clients = asyncio.run(two_replies())
        check("a later event loop gets a client of its own",
              second_clients[0] is not first_clients[0])
        check("and its requests are answered too, not refused for a closed loop",
              second_texts == ["Hello.", "Hello."], second_texts)

        # A sub-agent runs its own loop on a thread, once per task: a client
        # kept for each of those loops was a pair of sockets left open per task.
        import gc
        import threading as _threading
        clients_before = sum(1 for _ in gc.get_objects()
                             if type(_).__name__ == "AsyncClient" and type(_).__module__.startswith("ollama"))
        for _ in range(10):
            runner = _threading.Thread(target=lambda: asyncio.run(two_replies()))
            runner.start()
            runner.join()
        gc.collect()
        clients_after = sum(1 for _ in gc.get_objects()
                            if type(_).__name__ == "AsyncClient" and type(_).__module__.startswith("ollama"))
        check("ten sub-agent loops do not leave ten clients behind",
              clients_after - clients_before <= 1, f"{clients_before} -> {clients_after}")

    print("\n--- start-up does not load what only a web page needs ---")
    import subprocess
    probe = subprocess.run(
        [sys.executable, "-I", "-c",
         f"import sys; sys.path.insert(0, {ROOT!r}); import aetheris.app; "
         "print('bs4' in sys.modules)"],
        capture_output=True, text=True, timeout=120,
        env={**os.environ, "AETHERIS_HOME": HOME})
    check("importing the app leaves bs4 unloaded", probe.stdout.strip() == "False",
          (probe.stdout + probe.stderr)[-300:])
    from aetheris import websearch
    check("and a page is still read as text",
          websearch.strip_html("<p>one</p><script>x()</script><p>two</p>") == "one\ntwo")

    print("\n--- leaving during start-up does not wait for its hooks ---")
    start = time.monotonic()
    left = subprocess.run(
        [sys.executable, "-I", "-c",
         f"import sys, time; sys.path.insert(0, {ROOT!r}); from aetheris import app; "
         "print(app._in_daemon(lambda n: n + 1, 1).result()); app._in_daemon(time.sleep, 60)"],
        capture_output=True, text=True, timeout=120,
        env={**os.environ, "AETHERIS_HOME": HOME})
    check("a hook still running does not hold the program open",
          left.stdout.strip() == "2" and time.monotonic() - start < 45,
          f"{time.monotonic() - start:.1f}s {left.stderr[-300:]}")

    print("\n--- the prompt completes on a thread ---")
    from prompt_toolkit.input import create_pipe_input
    from prompt_toolkit.output import DummyOutput
    with create_pipe_input() as pipe:
        session = app._prompt_session(input=pipe, output=DummyOutput())
    check("complete_in_thread is on", bool(session.complete_in_thread))
finally:
    mcp_client.shutdown()
    os.chdir(cwd)

print()
if failures:
    print(f"{len(failures)} FAILURE(S): {failures}")
    sys.exit(1)
print("startup speed checks passed")
