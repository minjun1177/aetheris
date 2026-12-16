"""A stdio MCP server with one slow tool, for the background-call tests.

`wait` sleeps for its `seconds` and answers "waited <seconds>". Calls run on
threads of their own, so a cancellation or a second call is read while one
sleeps. Every message received is appended, one JSON per line, to the file
named by `--log`, so a test can see what the client sent - a
`notifications/cancelled` above all.

    python tests/fakes/slow_mcp.py --log calls.jsonl
"""
import argparse
import json
import sys
import threading
import time

parser = argparse.ArgumentParser()
parser.add_argument("--log", required=True)
log_path = parser.parse_args().log
write_lock = threading.Lock()


def send(message: dict) -> None:
    with write_lock:
        sys.stdout.write(json.dumps(message) + "\n")
        sys.stdout.flush()


def call(mid, arguments: dict) -> None:
    seconds = float(arguments.get("seconds") or 0)
    time.sleep(seconds)
    send({"jsonrpc": "2.0", "id": mid,
          "result": {"content": [{"type": "text", "text": f"waited {seconds:g}"}]}})


for line in sys.stdin:
    if not line.strip():
        continue
    message = json.loads(line)
    with open(log_path, "a", encoding="utf-8") as log:
        log.write(json.dumps(message) + "\n")
    method, mid = message.get("method"), message.get("id")
    if method == "initialize":
        send({"jsonrpc": "2.0", "id": mid, "result": {
            "protocolVersion": message["params"].get("protocolVersion", "2025-06-18"),
            "capabilities": {"tools": {}}, "serverInfo": {"name": "slow", "version": "1"}}})
    elif method == "tools/list":
        send({"jsonrpc": "2.0", "id": mid, "result": {"tools": [{
            "name": "wait", "description": "Sleep, then answer.",
            "inputSchema": {"type": "object",
                            "properties": {"seconds": {"type": "number"}}}}]}})
    elif method == "tools/call":
        threading.Thread(target=call, args=(mid, message["params"].get("arguments") or {}),
                         daemon=True).start()
    elif mid is not None:
        send({"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": "no such method"}})
