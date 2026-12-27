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
import re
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

from aetheris import app, hooks, mcp_client, providers, tui          # noqa: E402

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

# The same, starting only once the file `go` is there: what comes first is then
# decided by the test, not by how fast the machine is.
GATED = SLOW.replace("time.sleep(float(sys.argv[1]))",
                     "import os\nwhile not os.path.exists(sys.argv[1]): time.sleep(0.05)")


def configure(servers: dict) -> None:
    with open(mcp_client.USER_CONFIG_FILE, "w", encoding="utf-8") as f:
        json.dump({"mcpServers": servers}, f)
    mcp_client.load_servers(force=True)


cwd = os.getcwd()
os.chdir(HOME)          # no project .mcp.json from the checkout
try:
    print("\n--- MCP start-up does not hold the prompt ---")
    up = os.path.join(HOME, "up")
    configure({"slowpoke": {"command": sys.executable, "args": ["-c", GATED, up]},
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
    open(up, "w").close()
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

    # What start-up draws its first prompt with, before anybody was asked.
    waiting = providers.OllamaProvider({"base_url": host, "model": "llama3"})
    providers.ask_daemon = False
    try:
        start = time.monotonic()
        said = (waiting.supports_native_tools, waiting.ready())
        took = time.monotonic() - start
    finally:
        providers.ask_daemon = True
    check("start-up's first prompt takes the daemon as unasked, and at once",
          said == (False, "") and took < 0.5, (said, f"{took:.2f}s"))
    check("and keeps no answer from that", (host, "llama3") not in providers._ollama_capability_lists)

    print("\n--- what start-up left running lands in the conversation there is now ---")
    old, new = ([{"role": "system", "content": "old"}] for _ in range(2))
    chat = app._Chat(old, None, [])
    configure({"crashy": {"command": sys.executable, "args": ["-c", "import sys; sys.exit(3)"]}})
    mcp_client.connect_all_in_background()
    app._start_behind(chat, "startup")
    printed = io.StringIO()
    with redirect_stdout(printed):
        app._finish_startup()
        chat.messages = new                     # `/clear`
        import asyncio
        asyncio.run(asyncio.wait_for(app._watch_startup(), 30))
    check("a server that failed is said while the prompt is open",
          "crashy mcp:" in printed.getvalue(), printed.getvalue()[-200:])
    check("and the new conversation's prompt is the one rebuilt", new[0]["content"] != "old")
    check("with nothing left to wait for",
          app._starting is None and not mcp_client.startup_pending())

    print("\n--- a slow hook holds up nothing else, and is not lost when it is not waited for ---")
    finish_hook, real_start = threading.Event(), hooks.session_start

    def slow_hook(source: str):
        finish_hook.wait(30)
        hooks.session_context = "LATE-NOTE"
        said = hooks.Outcome()
        said.messages.append("LATE-MESSAGE")
        return said

    hooks.session_start = slow_hook
    chat = app._Chat([{"role": "system", "content": "old"}], None, [])
    configure({"crashy": {"command": sys.executable, "args": ["-c", "import sys; sys.exit(3)"]}})
    mcp_client.connect_all_in_background()
    printed = io.StringIO()
    try:
        app._start_behind(chat, "startup")

        async def watch_until(said: str) -> bool:
            watcher = asyncio.ensure_future(app._watch_startup())
            end = time.monotonic() + 15
            while said not in printed.getvalue() and time.monotonic() < end:
                await asyncio.sleep(0.05)
            watcher.cancel()
            return said in printed.getvalue()

        with redirect_stdout(printed):
            told = asyncio.run(watch_until("crashy mcp:"))
        check("a failed server is said while a hook still runs", told and app._starting is not None)
        threading.Timer(0.5, _thread.interrupt_main).start()
        with redirect_stdout(printed):
            app._finish_startup()
            start = time.monotonic()
            app._finish_startup()               # the next line sent
            took = time.monotonic() - start
        check("Ctrl+C skips the hook, for the lines after it too", took < 0.3, f"{took:.2f}s")
        check("which has said nothing yet", "LATE-MESSAGE" not in printed.getvalue())
        finish_hook.set()
        with redirect_stdout(printed):
            told = asyncio.run(watch_until("LATE-MESSAGE"))
        check("what it says later is still shown", told, printed.getvalue()[-200:])
        check("and is in the conversation's prompt", "LATE-NOTE" in chat.messages[0]["content"])
        check("once", printed.getvalue().count("LATE-MESSAGE") == 1 and app._starting is None)
    finally:
        finish_hook.set()
        hooks.session_start, hooks.session_context = real_start, ""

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

    print("\n--- start-up does not sit out Windows' retries of a closed port ---")
    # Windows tries a closed localhost port again for two seconds before it says
    # so. Elsewhere it is refused at once, so the wait is put in here.
    check("the default address is the one Ollama listens on, not one tried after ::1",
          "127.0.0.1" in config.defaults()["OLLAMA_HOST"], config.defaults()["OLLAMA_HOST"])
    tried, real_connect = [], socket.socket.connect

    def as_windows(self, address):
        tried.append(address)
        try:
            return real_connect(self, address)
        except ConnectionRefusedError:
            limit = self.gettimeout()
            if os.name != "nt":
                time.sleep(2 if limit is None else min(2, limit))
            if limit is not None and limit < 2:
                raise socket.timeout("timed out") from None
            raise

    with socket.socket() as closed:
        closed.bind(("127.0.0.1", 0))
        port = closed.getsockname()[1]
    socket.socket.connect = as_windows
    try:
        for name in ("127.0.0.1", "localhost"):
            away = providers.OllamaProvider({"base_url": f"http://{name}:{port}", "model": "llama3"})
            del tried[:]
            start = time.monotonic()
            native, problem = away.supports_native_tools, away.ready()      # the prompt, the banner
            took = time.monotonic() - start
            check(f"a daemon that is off at {name} is found out quickly", took < 1.5, f"{took:.2f}s")
            check("and is said to be off", not native and "not running" in problem, problem)
            check("having been asked once, not once for each",
                  len(tried) == len(set(tried)), tried)
    finally:
        socket.socket.connect = real_connect
    check("a daemon elsewhere still gets the whole time to answer",
          providers.ollama_client("http://box:11434", timeout=2.0)._client.timeout.connect == 2.0)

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

    if os.name != "nt":
        def gone(pid: int) -> bool:
            if not pid:
                return False            # it never started, so nothing was tested
            for _ in range(60):
                state = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)],
                                       capture_output=True, text=True).stdout.strip()
                if not state or state.startswith("Z"):
                    return True
                time.sleep(0.05)
            os.kill(pid, 9)
            return False

        def pid_in(path: str) -> int:
            for _ in range(600):
                if os.path.exists(path) and open(path).read().strip():
                    return int(open(path).read())
                time.sleep(0.05)
            return 0

        def leave_during(work: str, pid_file: str) -> tuple:
            """A program that does `work`, then ends once `pid_file` is there. (seconds, pid)."""
            script = (f"import os, sys, time; sys.path.insert(0, {ROOT!r}); "
                      f"from aetheris import app, hooks, mcp_client\n{work}\n"
                      f"for _ in range(600):\n"
                      f"    if os.path.exists({pid_file!r}) and open({pid_file!r}).read().strip(): break\n"
                      f"    time.sleep(0.05)\n"
                      f"print(time.time(), flush=True)\n")
            said = os.path.join(HOME, "left.txt")
            with open(said, "w") as out:
                subprocess.run([sys.executable, "-I", "-c", script], stdout=out,
                               stderr=subprocess.DEVNULL, timeout=120, cwd=HOME,
                               env={**os.environ, "AETHERIS_HOME": HOME})
            return time.time() - float(open(said).read().split()[-1]), pid_in(pid_file)

        child_pid = os.path.join(HOME, "child.pid")
        _, pid = leave_during(
            "app._in_daemon(hooks._run_claude, hooks.Hook('SessionStart', '*', "
            f"'sleep 60 & echo $! > {child_pid}', 'user', True, 50), '', '')", child_pid)
        check("what a hook left behind it is stopped too", gone(pid))

        serve = ("import json, os, sys, time; line = json.loads(sys.stdin.readline()); "
                 "print(json.dumps({'jsonrpc': '2.0', 'id': line['id'], %s}), flush=True); "
                 "open(%r, 'w').write(str(os.getpid())); time.sleep(60)")
        for label, answer, wrap in (
                ("one that failed to start and will not exit", "'error': {'message': 'no', 'code': 1}", False),
                ("one behind a shell that will not exit", "'error': {'message': 'no', 'code': 1}", True)):
            pid_file = os.path.join(HOME, f"server-{wrap}.pid")
            code = os.path.join(HOME, f"server-{wrap}.py")
            with open(code, "w", encoding="utf-8") as f:
                f.write(serve % (answer, pid_file))
            configure({"stuck": {"command": "sh", "args": ["-c", f"'{sys.executable}' '{code}'; true"]}
                       if wrap else {"command": sys.executable, "args": [code]}})
            took, pid = leave_during("mcp_client.connect_all_in_background()", pid_file)
            check(f"an MCP server is not left at exit: {label}", gone(pid) and took < 12, f"{took:.1f}s")

        hook_pid = os.path.join(HOME, "hook.pid")
        subprocess.run(
            [sys.executable, "-I", "-c",
             f"import os, sys, time; sys.path.insert(0, {ROOT!r}); from aetheris import app, hooks; "
             f"app._in_daemon(hooks._run_claude, hooks.Hook('SessionStart', '*', "
             f"'echo $$ > {hook_pid}; sleep 60', 'user', True, 50), '', ''); "
             f"[time.sleep(0.05) for _ in range(600) if not (os.path.exists({hook_pid!r}) "
             f"and open({hook_pid!r}).read().strip())]"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=120,
            env={**os.environ, "AETHERIS_HOME": HOME})
        check("and that hook is stopped, not left running past its timeout",
              gone(pid_in(hook_pid)))

        server_pid = os.path.join(HOME, "server.pid")
        stubborn = (f"import os, time; open({server_pid!r}, 'w').write(str(os.getpid())); time.sleep(60)")
        configure({"stubborn": {"command": sys.executable, "args": ["-c", stubborn]}})
        subprocess.run(             # a program that ends, its threads with it
            [sys.executable, "-I", "-c",
             f"import os, sys, time; sys.path.insert(0, {ROOT!r}); from aetheris import config, mcp_client; "
             f"mcp_client.connect_all_in_background(); "
             f"[time.sleep(0.05) for _ in range(600) if not (os.path.exists({server_pid!r}) "
             f"and open({server_pid!r}).read())]"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=120,
            cwd=HOME, env={**os.environ, "AETHERIS_HOME": HOME})
        check("nor is an MCP server that was still starting", gone(pid_in(server_pid)))

        print("\n--- the real app: the prompt first, the servers' tools in the first turn ---")
        import pty
        go = os.path.join(HOME, "go")
        app_home = tempfile.mkdtemp(prefix="startup-app-")
        with open(os.path.join(app_home, "mcp.json"), "w", encoding="utf-8") as f:
            json.dump({"mcpServers": {"gated": {"command": sys.executable, "args": ["-c", GATED, go]}}}, f)
        with FakeOllama(default="Hello.") as fake:
            with open(os.path.join(app_home, "settings.json"), "w", encoding="utf-8") as f:
                json.dump({"OLLAMA_HOST": fake.url, "CLAUDE_COMPAT": False}, f)
            master, slave = pty.openpty()
            running = subprocess.Popen(
                [sys.executable, "-I", "-c", f"import sys; sys.path.insert(0, {ROOT!r}); "
                 "from aetheris.app import cli; sys.argv = ['aetheris']; cli()"],
                stdin=slave, stdout=slave, stderr=slave, cwd=tempfile.mkdtemp(prefix="startup-cwd-"),
                start_new_session=True,
                env={**os.environ, "AETHERIS_HOME": app_home, "HOME": app_home, "TERM": "xterm",
                     "AETHERIS_ACCEPT_TERMS": "1", "AETHERIS_KEYRING": "off"})
            os.close(slave)
            screen_text = []

            def drain() -> None:
                while True:
                    try:
                        data = os.read(master, 65536)
                    except OSError:
                        return
                    if not data:
                        return
                    screen_text.append(data.decode("utf-8", "replace"))
                    for _ in range(data.count(b"\x1b[6n")):
                        os.write(master, b"\x1b[1;1R")      # where the cursor is, when asked

            threading.Thread(target=drain, daemon=True).start()

            def until(ready, seconds: float = 40) -> bool:
                end = time.monotonic() + seconds
                while time.monotonic() < end and not ready():
                    time.sleep(0.05)
                return bool(ready())
            try:
                check("the prompt is up while a server is still starting",
                      until(lambda: "\u276f" in "".join(screen_text)), repr("".join(screen_text)[-200:]))
                os.write(master, b"hi\r")
                check("the first turn waits for it", until(
                    lambda: "waiting for the MCP servers" in "".join(screen_text)) and not fake.chats)
                open(go, "w").close()
                check("and its first request lists that server's tools", until(lambda: fake.chats)
                      and "mcp__gated" in json.dumps(fake.chats[0]),
                      json.dumps(fake.chats[:1])[-300:])
            finally:
                running.kill()
                running.wait()
                os.close(master)

        print("\n--- the real app: the prompt before the hooks and before Ollama has answered ---")
        go = os.path.join(HOME, "go-hook")
        app_home = tempfile.mkdtemp(prefix="startup-hook-")
        gate = os.path.join(app_home, "gate.py")
        with open(gate, "w", encoding="utf-8") as f:
            f.write(f"import os, time\nwhile not os.path.exists({go!r}): time.sleep(0.05)\nprint('GATED-NOTE')\n")
        with open(os.path.join(app_home, "hooks.json"), "w", encoding="utf-8") as f:
            json.dump({"hooks": {"SessionStart": [{"hooks": [
                {"type": "command", "command": f"'{sys.executable}' '{gate}'"}]}]}}, f)

        def run_app(host: str) -> tuple:
            with open(os.path.join(app_home, "settings.json"), "w", encoding="utf-8") as f:
                json.dump({"OLLAMA_HOST": host, "CLAUDE_COMPAT": False}, f)
            master, slave = pty.openpty()
            process = subprocess.Popen(
                [sys.executable, "-I", "-c", f"import sys; sys.path.insert(0, {ROOT!r}); "
                 "from aetheris.app import cli; sys.argv = ['aetheris']; cli()"],
                stdin=slave, stdout=slave, stderr=slave, cwd=tempfile.mkdtemp(prefix="startup-cwd-"),
                start_new_session=True,
                env={**os.environ, "AETHERIS_HOME": app_home, "HOME": app_home, "TERM": "xterm",
                     "AETHERIS_ACCEPT_TERMS": "1", "AETHERIS_KEYRING": "off"})
            os.close(slave)
            shown = []

            def read() -> None:
                while True:
                    try:
                        data = os.read(master, 65536)
                    except OSError:
                        return
                    if not data:
                        return
                    shown.append(data.decode("utf-8", "replace"))
                    for _ in range(data.count(b"\x1b[6n")):
                        os.write(master, b"\x1b[1;1R")

            threading.Thread(target=read, daemon=True).start()
            return process, master, lambda: "".join(shown)

        with FakeOllama(default="Hello.", native_tools=True) as fake:
            running, master, shown = run_app(fake.url)
            try:
                check("the prompt is up while a SessionStart hook still runs",
                      until(lambda: "\u276f" in shown(), 20), repr(shown()[-200:]))
                os.write(master, b"hi\r")
                check("a line typed meanwhile waits for it",
                      until(lambda: "finishing start-up" in shown()) and not fake.chats)
                open(go, "w").close()
                check("and its request has what the hook said",
                      until(lambda: fake.chats) and "GATED-NOTE" in json.dumps(fake.chats[0]),
                      json.dumps(fake.chats[:1])[-300:])
                check("and the tool protocol the daemon said the model has",
                      bool(fake.chats and fake.chats[0].get("tools")))
            finally:
                running.kill()
                running.wait()
                os.close(master)

        running, master, shown = run_app(f"http://127.0.0.1:{port}")        # nothing listens there
        try:
            check("with Ollama off the prompt says so by itself, no key pressed",
                  until(lambda: "not running" in shown()), repr(shown()[-200:]))
            check("after it opened, not before",
                  -1 < shown().find("\u276f") < shown().find("not running"))
        finally:
            running.kill()
            running.wait()
            os.close(master)

    print("\n--- the prompt completes on a thread ---")
    from prompt_toolkit.input import create_pipe_input
    from prompt_toolkit.output import DummyOutput
    with create_pipe_input() as pipe:
        session = app._prompt_session(input=pipe, output=DummyOutput())
    check("complete_in_thread is on", bool(session.complete_in_thread))

    print("\n--- the prompt between its rules ---")
    from prompt_toolkit.data_structures import Size
    from aetheris import modes, promptkeys

    class Tall(DummyOutput):
        def get_size(self):
            return Size(rows=20, columns=60)

    def drawn(typed, note=""):
        """What the prompt shows while `typed` is in it, and once it was sent."""
        open_rows, sent = [], []
        with create_pipe_input() as pipe:
            session = app._prompt_session(input=pipe, output=Tall())

            def look(running):
                shown = running.renderer.last_rendered_screen
                if shown is None or running.is_done:
                    return
                rows = ["".join(shown.data_buffer[y][x].char for x in range(60)).rstrip()
                        for y in range(shown.height)]
                open_rows[:] = rows
                if session.default_buffer.text == typed:
                    running.loop.call_later(0.2, lambda: pipe.send_text("\r"))

            session.app.after_render += look
            promptkeys._note = (note, time.monotonic() + 30)
            pipe.send_text(typed)

            def message():
                text = app._open_prompt()
                if session.app.is_done:
                    sent.append(text)
                return text

            async def ask():
                return await session.prompt_async(lambda: config.ANSI(message()))
            real_width, config.tw = config.tw, lambda: 60
            try:
                asyncio.run(ask())
            finally:
                config.tw = real_width
                promptkeys._note, promptkeys._note_timer = ("", 0.0), None
        check("the box is at the bottom of the terminal, and nothing is over it",
              len(open_rows) == 20 and bool(open_rows[-1]) and not any(open_rows[:-5]), str(open_rows))
        return [row for row in open_rows if row], sent

    rows, sent = drawn("hello")
    check("the line that stays behind once it is sent has no rule",
          bool(sent) and all("─" not in text and "❯" in text for text in sent), str(sent))
    check("a rule above, the line, a rule right under it, the mode",
          len(rows) == 4 and rows[0] == rows[2] == "─" * 60 and rows[1] == "❯ hello"
          and rows[3].strip() == re.sub(r"\x1b\[[0-9;]*m", "", modes.status_line()).strip(), str(rows))
    rows, _ = drawn("hello", note="Press Ctrl+C again to quit")
    check("a note is not hidden by the rule: it has the mode line's row",
          len(rows) == 4 and rows[3] == "  Press Ctrl+C again to quit", str(rows))
    rows, _ = drawn("!ls")
    check("a shell line keeps its heading, under the rule",
          len(rows) == 5 and rows[0] == "─" * 60 and "Shell" in rows[1] and rows[2] == "❯ !ls", str(rows))
    marks = {name: re.sub(r"\x1b\[[0-9;]*m", "", modes._SHOWN[name][0]) for name in modes.MODES}
    check("the modes that wait have a pause of blocks, which no terminal has an emoji for",
          marks["manual"] == "\u258c\u258c manual" and marks["plan"] == "\u258c\u258c plan mode on"
          and not any("\u23f8" in mark for mark in marks.values()), str(marks))
finally:
    mcp_client.shutdown()
    os.chdir(cwd)

print()
if failures:
    print(f"{len(failures)} FAILURE(S): {failures}")
    sys.exit(1)
print("startup speed checks passed")
