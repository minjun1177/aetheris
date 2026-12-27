"""A scripted Ollama server: the real HTTP API, with replies written in advance.

The in-process tests swap `providers._active` for a scripted provider, which
checks everything above the provider and nothing below it. This answers on a
real port instead, so a test - or a person in tmux - can run the real `aetheris`
against it: the `ollama` client, `/api/show` deciding between the text and the
native tool protocol, ndjson streaming cut at awkward places, retries, and a
model that is not installed.

    with FakeOllama([("HELLO", ["Hi."]),
                     ("WRITE", [tool("write_file", filepath="a.py", content="x = 1\\n"),
                                "Written."])]) as fake:
        ... point OLLAMA_HOST at fake.url, run aetheris ...
        fake.chats          # every /api/chat body received, in order

**How a reply is chosen.** The trigger is looked for in the newest message the
person typed - a `user` message that does not start with `[`, which is how
tool results and the harness's own notes start. Reply *n* answers the *n*-th
request since that message, so a script reads as the turn: a tool call, then
another, then the answer. Once the script runs out, a request whose last
message is a tool result gets `after_tool`, and anything else `default`.

**The two protocols.** By default `/api/show` says the model cannot call tools,
and the harness uses the text protocol: a `tool(...)` reply is written as a
`<tool_call>` block, with `content=` sent as a raw `<content>` block. With
`native_tools=True` it says it can, and the same `tool(...)` comes back in
`message.tool_calls`, the way Ollama sends one.

Also runnable, for driving the app by hand:

    python tests/fakes/fake_ollama.py --port 11500 --script scenario.json [--native]

where scenario.json maps a trigger to its replies, a reply being a string or
{"tool": name, "arguments": {...}, "content": "..."}.
"""

import argparse
import json
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

DEFAULT_MODEL = "gemma4:e4b"         # config.MODEL's default, so no --model is needed


class ToolReply:
    """One tool call, written the way the protocol in use writes it."""

    def __init__(self, name: str, arguments: dict, content=None):
        self.name, self.arguments, self.content = name, dict(arguments), content

    def as_text(self) -> str:
        body = json.dumps({"name": self.name, "arguments": self.arguments}, ensure_ascii=False)
        if self.content is not None:
            body += f"\n<content>\n{self.content}\n</content>"
        return f"<tool_call>\n{body}\n</tool_call>"

    def as_native(self) -> dict:
        arguments = dict(self.arguments)
        if self.content is not None:
            arguments["content"] = self.content
        return {"function": {"name": self.name, "arguments": arguments}}


def tool(name: str, content=None, **arguments) -> ToolReply:
    """A tool call reply. `content` is the raw block (text) or the argument (native)."""
    return ToolReply(name, arguments, content)


class Cut:
    """A reply that ran into `num_predict` or the end of the window.

    As the real server (0.40) sends one: `done_reason` is "length", and a native
    call arrives anyway, holding what had been written of its arguments.
    """

    def __init__(self, reply):
        self.reply = reply


def cut(reply) -> Cut:
    """`reply`, stopped by a token limit where it ends."""
    return Cut(reply)


def _is_typed(message: dict) -> bool:
    content = message.get("content") or ""
    return message.get("role") == "user" and not content.lstrip().startswith("[")


class FakeOllama:
    """The server. `start()` binds a free port; `url` is what OLLAMA_HOST takes."""

    def __init__(self, script=(), *, native_tools: bool = False, models=(DEFAULT_MODEL,),
                 context_length: int = 32768, chunk: int = 7,
                 after_tool: str = "Done.", default: str = "Hello.", port: int = 0,
                 thinking=None, delay: float = 0):
        self.script = list(script)
        self.thinking = thinking      # /api/show's `thinking` object, or None to leave it out
        self.native_tools = native_tools
        self.delay = delay            # seconds between a chat's pieces: a reply to type during
        self.models = list(models)
        self.context_length = context_length
        self.chunk = max(1, chunk)
        self.after_tool, self.default = after_tool, default
        self.chats = []               # /api/chat bodies, in the order they came
        self.shows = []               # model names /api/show was asked about
        self._failures = []           # (status, message) to answer the next chats with
        self._lock = threading.Lock()
        self._server = ThreadingHTTPServer(("127.0.0.1", port), self._handler())
        self._server.daemon_threads = True
        self._thread = None

    # -- running it ---------------------------------------------------------

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self._server.server_address[1]}"

    def start(self) -> "FakeOllama":
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()
        return self

    def stop(self) -> None:
        self._server.shutdown()
        self._server.server_close()

    def __enter__(self):
        return self.start()

    def __exit__(self, *exc):
        self.stop()

    def fail_next(self, status: int = 503, times: int = 1, message: str = "overloaded") -> None:
        """Answer the next `times` chat requests with this error instead."""
        with self._lock:
            self._failures += [(status, message)] * times

    # -- choosing a reply ---------------------------------------------------

    def reply_for(self, messages: list):
        """The scripted reply to a conversation: a string or a ToolReply."""
        typed_at = max((i for i, m in enumerate(messages) if _is_typed(m)), default=-1)
        if typed_at >= 0:
            typed = messages[typed_at].get("content") or ""
            step = sum(1 for m in messages[typed_at + 1:] if m.get("role") == "assistant")
            for trigger, replies in self.script:
                if trigger in typed and step < len(replies):
                    return replies[step]
        last = (messages[-1].get("content") or "") if messages else ""
        return self.after_tool if last.startswith("[Tool Result") else self.default

    def _chunks(self, model: str, reply) -> list:
        """The ndjson lines of one streamed answer."""
        calls, reason = [], "stop"
        if isinstance(reply, Cut):
            reply, reason = reply.reply, "length"
        if isinstance(reply, ToolReply):
            if self.native_tools:
                text, calls = "", [reply.as_native()]
            else:
                text = reply.as_text()
        else:
            text = str(reply)
        # Small, uneven pieces: a `<tool_call>` tag or a multi-byte character
        # split across two chunks is what the stream filter has to survive.
        pieces = [text[i:i + self.chunk] for i in range(0, len(text), self.chunk)] or [""]
        lines = [{"model": model, "created_at": "2026-01-01T00:00:00Z",
                  "message": {"role": "assistant", "content": piece}, "done": False}
                 for piece in pieces]
        if calls:
            lines[-1]["message"]["tool_calls"] = calls
        lines.append({"model": model, "created_at": "2026-01-01T00:00:00Z",
                      "message": {"role": "assistant", "content": ""},
                      "done": True, "done_reason": reason,
                      "total_duration": 120_000_000, "eval_duration": 80_000_000,
                      "prompt_eval_count": 50 + sum(len(json.dumps(line)) for line in lines) // 50,
                      "eval_count": max(1, len(text) // 4)})
        return lines

    # -- the HTTP side ------------------------------------------------------

    def _handler(self):
        fake = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args):
                pass

            def _send(self, status, payload, ndjson=False):
                if ndjson and fake.delay:
                    self.send_response(status)
                    self.send_header("Content-Type", "application/x-ndjson")
                    self.send_header("Connection", "close")
                    self.end_headers()
                    self.close_connection = True
                    try:
                        for line in payload:
                            self.wfile.write((json.dumps(line, ensure_ascii=False) + "\n").encode())
                            self.wfile.flush()
                            time.sleep(fake.delay)
                    except OSError:
                        pass                  # stopped: nobody is reading any more
                    return
                if ndjson:
                    body = "".join(json.dumps(p, ensure_ascii=False) + "\n" for p in payload)
                    kind = "application/x-ndjson"
                else:
                    body, kind = json.dumps(payload, ensure_ascii=False), "application/json"
                data = body.encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", kind)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def _body(self) -> dict:
                length = int(self.headers.get("Content-Length") or 0)
                try:
                    data = json.loads(self.rfile.read(length) or b"{}")
                except ValueError:
                    return {}
                return data if isinstance(data, dict) else {}

            def _missing(self, model):
                self._send(404, {"error": f"model '{model}' not found"})

            def do_GET(self):                                     # noqa: N802
                path = self.path.split("?", 1)[0]
                if path == "/api/tags":
                    return self._send(200, {"models": [
                        {"name": name, "model": name, "size": 3_000_000_000,
                         "modified_at": "2026-01-01T00:00:00Z", "digest": "0" * 64,
                         "details": {"format": "gguf", "family": "fake",
                                     "parameter_size": "4B", "quantization_level": "Q4_K_M"}}
                        for name in fake.models]})
                if path == "/api/version":
                    return self._send(200, {"version": "0.12.0"})
                if path == "/api/ps":
                    return self._send(200, {"models": []})
                if path == "/":
                    return self._send(200, "Ollama is running")
                self._send(404, {"error": "not found"})

            def do_HEAD(self):                                    # noqa: N802
                self.send_response(200)
                self.send_header("Content-Length", "0")
                self.end_headers()

            def do_POST(self):                                    # noqa: N802
                path = self.path.split("?", 1)[0]
                body = self._body()
                model = body.get("model") or body.get("name") or ""
                if path == "/api/show":
                    fake.shows.append(model)
                    if model not in fake.models:
                        return self._missing(model)
                    capabilities = ["completion"] + (["tools"] if fake.native_tools else [])
                    shown = {} if fake.thinking is None else {"thinking": fake.thinking}
                    return self._send(200, {
                        **shown,
                        "capabilities": capabilities,
                        "template": "{{ .Prompt }}",
                        "details": {"format": "gguf", "family": "fake", "parameter_size": "4B"},
                        "model_info": {"general.architecture": "fake",
                                       "fake.context_length": fake.context_length}})
                if path == "/api/chat":
                    with fake._lock:
                        fake.chats.append(body)
                        failure = fake._failures.pop(0) if fake._failures else None
                    if failure:
                        return self._send(failure[0], {"error": failure[1]})
                    if model not in fake.models:
                        return self._missing(model)
                    reply = fake.reply_for(body.get("messages") or [])
                    lines = fake._chunks(model, reply)
                    if body.get("stream", True):
                        return self._send(200, lines, ndjson=True)
                    # Not streamed: one object, the pieces joined back up.
                    whole = dict(lines[-1])
                    whole["message"] = {"role": "assistant", "content": "".join(
                        line["message"]["content"] for line in lines)}
                    calls = [c for line in lines for c in line["message"].get("tool_calls", [])]
                    if calls:
                        whole["message"]["tool_calls"] = calls
                    return self._send(200, whole)
                self._send(404, {"error": "not found"})

        return Handler


def _from_json(script: dict) -> list:
    """{trigger: [reply, ...]} from a scenario file, as `FakeOllama` takes it."""
    out = []
    for trigger, replies in script.items():
        built = []
        for reply in replies if isinstance(replies, list) else [replies]:
            if isinstance(reply, dict) and reply.get("tool"):
                built.append(ToolReply(reply["tool"], reply.get("arguments") or {},
                                       reply.get("content")))
            else:
                built.append(str(reply))
        out.append((trigger, built))
    return out


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="A scripted Ollama server.")
    parser.add_argument("--port", type=int, default=0, help="0 picks a free one")
    parser.add_argument("--script", help="JSON file: {trigger: [reply, ...]}")
    parser.add_argument("--native", action="store_true", help="say the model can call tools")
    parser.add_argument("--model", action="append", help=f"a model it has (default {DEFAULT_MODEL})")
    parser.add_argument("--delay", type=float, default=0, help="seconds between a reply's pieces")
    parser.add_argument("--log", help="append each chat request's last message here")
    args = parser.parse_args(argv)
    script = []
    if args.script:
        with open(args.script, encoding="utf-8") as handle:
            script = _from_json(json.load(handle))
    fake = FakeOllama(script, native_tools=args.native, port=args.port, delay=args.delay,
                      models=args.model or [DEFAULT_MODEL]).start()
    print(fake.url, flush=True)
    seen = 0
    try:
        while True:
            time.sleep(0.2)
            if args.log and len(fake.chats) > seen:
                with open(args.log, "a", encoding="utf-8") as handle:
                    for chat in fake.chats[seen:]:
                        last = (chat.get("messages") or [{}])[-1].get("content", "")
                        handle.write(json.dumps({"last": last[:200]}, ensure_ascii=False) + "\n")
                seen = len(fake.chats)
    except KeyboardInterrupt:
        fake.stop()
    return 0


if __name__ == "__main__":
    sys.exit(main())
