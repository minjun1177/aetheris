"""A scripted language server on stdio, for the LSP tests.

Content-Length framing, as a real server. Every message received is appended,
one JSON per line, to the file named by `--log`, so a test can see what the
client sent. Answers come from `--script` (JSON): `diagnostics` maps a file's
basename to the list published on didOpen/didChange; every other request
method maps to its result (default null). `also` maps a basename to a list
published for that file, in the same folder, whenever any file is opened or
changed - a change that breaks another file.

    python tests/fakes/fake_lsp.py --log calls.jsonl --script s.json

Flags for the failure tests: `--banner` writes a line to stdout before
anything else, `--silent M` never answers method M, `--crash M` exits on it,
`--ask-config` asks for `fake.option` after `initialized`, `--slow-start S`
sleeps before answering `initialize`, `--no-publish` never publishes
diagnostics, `--echo-env` answers hover with the names in its environment,
`--ask-refresh` sends `workspace/diagnostic/refresh` after `initialized`, and
`--progress-publish S` publishes [] at once, then the scripted list S seconds
later inside a `$/progress` begin/end - as rust-analyzer does around cargo check.
`--raw-uri` publishes uris percent-decoded, as some servers spell them, and
`--flood N` answers `initialized` with a request and then N bytes of log
messages before it reads anything more - a server busy writing.
"""
import argparse
import json
import os
import sys
import time
import urllib.parse

parser = argparse.ArgumentParser()
parser.add_argument("--log", required=True)
parser.add_argument("--script", default="")
parser.add_argument("--banner", action="store_true")
parser.add_argument("--silent", default="")
parser.add_argument("--crash", default="")
parser.add_argument("--ask-config", action="store_true")
parser.add_argument("--slow-start", type=float, default=0.0)
parser.add_argument("--no-publish", action="store_true")
parser.add_argument("--echo-env", action="store_true")
parser.add_argument("--ask-refresh", action="store_true")
parser.add_argument("--progress-publish", type=float, default=0.0)
parser.add_argument("--raw-uri", action="store_true")
parser.add_argument("--flood", type=int, default=0)
opts = parser.parse_args()
script = {}
if opts.script:
    with open(opts.script, encoding="utf-8") as handle:
        script = json.load(handle)
stdin, stdout = sys.stdin.buffer, sys.stdout.buffer


def log(message: dict) -> None:
    with open(opts.log, "a", encoding="utf-8") as handle:
        handle.write(json.dumps(message) + "\n")


def send(message: dict) -> None:
    body = json.dumps(message).encode("utf-8")
    stdout.write(b"Content-Length: %d\r\n\r\n" % len(body) + body)
    stdout.flush()


def read() -> dict | None:
    length = None
    while True:
        line = stdin.readline()
        if not line:
            return None
        line = line.strip()
        if not line:
            break
        if line.lower().startswith(b"content-length:"):
            length = int(line.split(b":", 1)[1])
    return json.loads(stdin.read(length))


def publish(uri: str) -> None:
    if opts.no_publish:
        return
    name = urllib.parse.unquote(uri.rsplit("/", 1)[-1])
    found = script.get("diagnostics", {}).get(name, [])
    if opts.raw_uri:
        uri = urllib.parse.unquote(uri)
    if opts.progress_publish:
        send({"jsonrpc": "2.0", "method": "textDocument/publishDiagnostics",
              "params": {"uri": uri, "diagnostics": []}})
        send({"jsonrpc": "2.0", "method": "$/progress",
              "params": {"token": "check", "value": {"kind": "begin", "title": "check"}}})
        time.sleep(opts.progress_publish)
    send({"jsonrpc": "2.0", "method": "textDocument/publishDiagnostics",
          "params": {"uri": uri, "diagnostics": found}})
    folder = uri.rsplit("/", 1)[0]
    for other, items in script.get("also", {}).items():
        send({"jsonrpc": "2.0", "method": "textDocument/publishDiagnostics",
              "params": {"uri": f"{folder}/{other}", "diagnostics": items}})
    if opts.progress_publish:
        send({"jsonrpc": "2.0", "method": "$/progress",
              "params": {"token": "check", "value": {"kind": "end"}}})


if opts.banner:
    stdout.write(b"hello from a chatty server\n")
    stdout.flush()

while True:
    message = read()
    if message is None:
        break
    log(message)
    method = message.get("method", "")
    if opts.crash and method == opts.crash:
        sys.stderr.write("boom: the fake was told to crash\n")
        sys.exit(3)
    if "id" in message and method:
        if method == opts.silent:
            continue
        if method == "initialize":
            time.sleep(opts.slow_start)
            result = {"capabilities": {
                "textDocumentSync": 1, "definitionProvider": True, "referencesProvider": True,
                "hoverProvider": True, "documentSymbolProvider": True,
                "workspaceSymbolProvider": True, "implementationProvider": True,
                "callHierarchyProvider": True}}
        elif method == "textDocument/hover" and opts.echo_env:
            result = {"contents": " ".join(sorted(os.environ))}
        else:
            result = script.get(method)
        send({"jsonrpc": "2.0", "id": message["id"], "result": result})
        if method == "shutdown":
            continue
    elif "id" in message:
        continue                            # a reply to our own request: logged above
    elif method == "initialized" and opts.flood:
        time.sleep(0.5)                 # not reading: the client's big write fills the pipe
        send({"jsonrpc": "2.0", "id": "fl-1", "method": "workspace/configuration",
              "params": {"items": [{"section": "x"}]}})
        chunk = "x" * 4000
        for _ in range(opts.flood // 4000):
            send({"jsonrpc": "2.0", "method": "window/logMessage",
                  "params": {"type": 4, "message": chunk}})
    elif method == "initialized" and opts.ask_refresh:
        send({"jsonrpc": "2.0", "id": "rf-1", "method": "workspace/diagnostic/refresh", "params": None})
    elif method == "initialized" and opts.ask_config:
        send({"jsonrpc": "2.0", "id": "cfg-1", "method": "workspace/configuration",
              "params": {"items": [{"section": "fake.option"}, {"section": "fake.missing"}]}})
    elif method == "textDocument/didOpen":
        publish(message["params"]["textDocument"]["uri"])
    elif method == "textDocument/didChange":
        publish(message["params"]["textDocument"]["uri"])
    elif method == "exit":
        break
