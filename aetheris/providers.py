"""Model providers: Ollama, Anthropic, OpenAI (and compatible), Google Gemini.

The harness asks for tool calls as `<tool_call>` text rather than through each
vendor's function-calling API, so a provider only has to do one thing: turn a
list of messages into a stream of text. That is why each of these is a few
dozen lines and needs no SDK - the wire formats differ, the job does not.

Every provider yields the same events, whatever it is talking to:

    {"text": "..."}                        a piece of the reply
    {"thinking": "..."}                    reasoning, where the provider sends it
    {"done": True, "prompt_tokens": N, "completion_tokens": M,
     "total_seconds": f, "eval_seconds": f,
     "cut": True}                          `cut` when a token limit ended the reply

Credentials come from the environment first, then `~/.aetheris/providers.json`,
which is written with owner-only permissions. Nothing is ever stored in the
project directory - that is a place people commit from.
"""

import asyncio
import contextvars
import json
import os
import re
import threading
import time

from aetheris import paths

from aetheris import atomic
from aetheris import keystore
from aetheris.sse import iter_sse


CONFIG_DIR = paths.home()
CONFIG_PATH = os.path.join(CONFIG_DIR, "providers.json")

HTTP_TIMEOUT = (10, 600)          # (connect, read): a long reply is not a hang


def _requests():
    import requests
    return requests


class ProviderError(RuntimeError):
    """A request the provider refused, with what deciding to retry it needs.

    Still a RuntimeError, so everything that caught one before catches this.
    """

    def __init__(self, message: str, status: int = 0, retry_after: float | None = None):
        super().__init__(message)
        self.status = status
        self.retry_after = retry_after


# ---------------------------------------------------------------------------
# message shaping
# ---------------------------------------------------------------------------

class _PartialCalls:
    """Collects tool calls that arrive as a stream of JSON fragments.

    Anthropic and OpenAI both send a tool call's arguments a few characters at
    a time, so nothing can be parsed until the last fragment has landed. Each
    call is kept under the index or id the provider tags it with, and turned
    into an event only when the provider says it is finished.
    """

    def __init__(self):
        self.calls = {}

    def start(self, key, name: str = "", call_id: str = "") -> None:
        entry = self.calls.setdefault(key, {"name": "", "id": "", "json": ""})
        if name:
            entry["name"] = name
        if call_id:
            entry["id"] = call_id

    def feed(self, key, fragment: str) -> None:
        if key in self.calls and fragment:
            self.calls[key]["json"] += fragment

    def progress(self, key) -> dict:
        """The call so far, so the spinner can say what is being written."""
        entry = self.calls.get(key) or {}
        return {"call_progress": (entry.get("name", ""), entry.get("json", ""))}

    def take(self, key):
        entry = self.calls.pop(key, None)
        return _decode_call(entry) if entry else None

    def drain(self):
        for key in list(self.calls):
            event = self.take(key)
            if event:
                yield event


def _decode_call(entry: dict):
    """One collected call as a `tool_call` event, or None if it has no name."""
    name = (entry.get("name") or "").strip()
    if not name:
        return None
    blob = (entry.get("json") or "").strip()
    call = {"name": name, "id": entry.get("id", ""), "arguments": {}}
    if not blob:
        return {"tool_call": call}         # a tool that takes no arguments
    try:
        arguments = json.loads(blob)
    except json.JSONDecodeError as error:
        # The provider built this JSON, so this should not happen - but saying
        # so beats calling the tool with nothing and reporting a bad result.
        call["error"] = f"the arguments were not valid JSON ({error})"
        return {"tool_call": call}
    call["arguments"] = arguments if isinstance(arguments, dict) else {}
    return {"tool_call": call}


def token_budget(max_tokens: int | None) -> int:
    """The output cap to send, as an int.

    Every hosted API rejects a float here, and the setting is easy to write as
    one (`4096 * 1.5` is 6144.0), so it is coerced in the one place they all
    pass through rather than trusted at four call sites.
    """
    from aetheris import config       # lazily, like everywhere else here - see the header
    return int(max_tokens or config.NUM_PREDICT)


def split_system(messages: list) -> tuple:
    """Separate the system prompt from the conversation.

    Ollama and OpenAI take it as a message; Anthropic and Gemini take it as its
    own field.
    """
    system = "\n\n".join(m.get("content", "") for m in messages
                         if m.get("role") == "system").strip()
    rest = [m for m in messages if m.get("role") != "system"]
    return system, rest


def _plain(message: dict) -> bool:
    """A message of text, not one of `tool_turns`' call or result messages."""
    return message.get("role") != "tool" and "tool_calls" not in message


def merge_runs(messages: list) -> list:
    """Collapse consecutive same-role messages into one.

    The harness appends every tool result as its own user message, so a turn
    routinely ends up with several in a row. Some APIs reject that. A call or
    a result in the provider's own shape (`tool_turns`) is kept as it is.
    """
    merged = []
    for message in messages:
        content = message.get("content", "")
        if not _plain(message):
            merged.append(dict(message))
        elif merged and merged[-1]["role"] == message.get("role") and _plain(merged[-1]):
            merged[-1]["content"] += "\n\n" + content
        else:
            merged.append({"role": message.get("role", "user"), "content": content})
    return merged


def carried_images(message: dict) -> list:
    """The image paths a message carries, capped, as a list.

    Images live beside `content` rather than inside it (see `images.py`), so
    every function above this one goes on seeing the plain string it expects.
    """
    from aetheris import config
    found = message.get("images")
    if not isinstance(found, list):
        return []
    return [p for p in found if isinstance(p, str) and p][:config.IMAGE_MAX_PER_MESSAGE]


def has_images(messages: list) -> bool:
    return any(carried_images(m) for m in messages)


def _encoded(message: dict) -> list:
    """(base64, media type) for each image on a message that could be read.

    A file that has gone since it was attached is skipped rather than fatal: a
    resumed conversation whose screenshot was tidied away should still answer
    about everything else that was said.
    """
    from aetheris import images
    out = []
    for path in carried_images(message):
        data, kind, _note = images.encode(path)
        if data:
            out.append((data, kind))
    return out


def merge_runs_with_images(messages: list) -> list:
    """`merge_runs`, keeping the image paths of everything it merged.

    Merging drops keys other than role and content, which would silently throw
    an attachment away the moment a tool result landed after it.
    """
    merged = []
    for message in messages:
        content = message.get("content", "")
        pictures = carried_images(message)
        if not _plain(message):
            merged.append(dict(message))
        elif merged and merged[-1]["role"] == message.get("role") and _plain(merged[-1]):
            merged[-1]["content"] += "\n\n" + content
            merged[-1]["images"] = merged[-1].get("images", []) + pictures
        else:
            merged.append({"role": message.get("role", "user"),
                           "content": content, "images": pictures})
    return [{k: v for k, v in m.items() if k != "images" or v} for m in merged]


# ---------------------------------------------------------------------------
# prompt caching
# ---------------------------------------------------------------------------
#
# Every request re-sends the whole conversation, and the front of it never
# changes: about 6,000 tokens of system prompt and tool schemas, of which the
# 33 tool descriptions are two thirds. A turn that takes sixteen requests sends
# that sixteen times. Against Ollama it is re-counted but not re-computed -
# llama.cpp reuses the KV cache for an unchanged prefix - so it costs context
# budget and nothing else. Against a hosted API it is billed every time.
#
# The three hosted providers divide into two kinds, and only one needs code:
#
#   Anthropic  explicit. A `cache_control` breakpoint marks where the cacheable
#              prefix ends. Nothing is cached without one. `_cached_system`.
#   OpenAI     automatic, on by default above a per-model minimum. Nothing to
#              send; the only gap was that nobody could see whether it worked.
#   Gemini     automatic ("implicit caching") on 2.5 and newer, same story.
#
# So what all three needed was the *reporting*: `cached_tokens` on the `done`
# event. Caching is a prefix match, and a single byte that moves invalidates
# everything after it - which fails silently, as a bill rather than an error.
# The number that says whether it is working is the only thing that separates
# "cached" from "assumed to be cached" (invariant 5.10).
#
# What must stay true for any of it to work, in this codebase:
#   * `systemprompt()` must be byte-identical between requests. No clock, no
#     uuid, no set iterated into text. It is, and `test_caching.py` checks it.
#   * the tool list must be sent in the same order every time. It is: both
#     `toolspec.native_schema` and `mcp_client.native_tool_schemas` walk fixed
#     lists.
#   * rewriting history rewrites the prefix. `context._trim_tool_results` and
#     the `<SUMMARY>` that compression puts into `messages[0]` both do, and
#     both cost one cache miss when they happen. They converge - a result is
#     not trimmed twice - so this is a miss, not a permanent one.

_CACHE_BREAKPOINT = {"type": "ephemeral"}       # the 5-minute TTL; a read refreshes it


# ---------------------------------------------------------------------------
# tool calls in the provider's own shape
# ---------------------------------------------------------------------------
#
# The history keeps a call as `<tool_call>` text and its result as a user
# message (ARCHITECTURE §3), so one conversation replays on any provider. A
# model with a real tool interface was trained on its own shape, though, so
# where that shape needs nothing the history does not hold it is rebuilt on
# the way out: OpenAI's `tool_calls` and `tool` messages, Ollama's the same
# with `tool_name`. Not for Anthropic or Gemini: a tool call sent back there
# must carry the signed reasoning it came with (thinking blocks, thought
# signatures) or the request is refused, and the history does not keep that.

_CALL_BLOCK = re.compile(r"<tool_call>\s*(\{.*?\})\s*</tool_call>", re.DOTALL)
_RESULT_HEAD = re.compile(r"\[Tool Result for '([^']*)'\]:\n?")


def _calls_in(text: str):
    """(what was said, [(name, arguments)]) for a reply whose every call is
    plain JSON, else None - a raw `<content>` block or a broken call stays text."""
    calls = []
    for body in _CALL_BLOCK.findall(text):
        try:
            parsed = json.loads(body)
        except ValueError:
            return None
        if (not isinstance(parsed, dict) or not isinstance(parsed.get("name"), str)
                or not isinstance(parsed.get("arguments") or {}, dict)):
            return None
        calls.append((parsed["name"], parsed.get("arguments") or {}))
    if not calls or text.count("<tool_call>") != len(calls):
        return None
    return _CALL_BLOCK.sub("", text).strip(), calls


def tool_turns(messages: list, style: str) -> list:
    """`messages` with each call and its results in `style` ("openai", "ollama").

    A reply's calls are paired with the result messages after it, in order and
    by name. An exchange that does not pair - a turn stopped between calls, a
    result carrying a picture - is left as the text it was. Anything else said
    among the results (a nudge, a note) follows them as a user message. Ids are
    the position, so a request repeats its prefix byte for byte for the cache.
    """
    out, index = [], 0
    while index < len(messages):
        message = messages[index]
        parsed = (_calls_in(message["content"]) if message.get("role") == "assistant"
                  and isinstance(message.get("content"), str) else None)
        if parsed is None:
            out.append(message)
            index += 1
            continue
        said, calls = parsed
        results, notes, after = [], [], index + 1
        while after < len(messages) and messages[after].get("role") == "user":
            follow = messages[after]
            head = _RESULT_HEAD.match(follow.get("content") or "")
            if head and len(results) < len(calls) and not carried_images(follow):
                results.append((head.group(1), follow["content"][head.end():]))
            else:
                notes.append(follow)
            after += 1
        if len(results) != len(calls) or any(got[0] != call[0]
                                             for got, call in zip(results, calls)):
            out.append(message)
            index += 1
            continue
        if style == "openai":
            ids = [f"call_{index}_{k}" for k in range(len(calls))]
            out.append({"role": "assistant", "content": said or None, "tool_calls": [
                {"id": ids[k], "type": "function",
                 "function": {"name": name, "arguments": json.dumps(arguments,
                                                                    ensure_ascii=False)}}
                for k, (name, arguments) in enumerate(calls)]})
            out += [{"role": "tool", "tool_call_id": ids[k], "content": text}
                    for k, (_name, text) in enumerate(results)]
        else:
            out.append({"role": "assistant", "content": said, "tool_calls": [
                {"function": {"name": name, "arguments": arguments}}
                for name, arguments in calls]})
            out += [{"role": "tool", "tool_name": name, "content": text}
                    for name, text in results]
        out += notes
        index = after
    return out


def _openai_messages(messages: list, structured: bool = False) -> list:
    """OpenAI's messages, with any images as content parts beside the text.

    A message with no image keeps its plain string content. OpenAI accepts the
    part list everywhere, but sending one for every message would change the
    shape of every request this harness has ever made for no reason - and the
    OpenAI-compatible servers behind `base_url` are not all as forgiving.
    `structured`, when tools go with the request: calls as `tool_turns`.
    """
    if structured:
        messages = tool_turns(messages, "openai")
    if not has_images(messages):
        return merge_runs(messages)
    out = []
    for message in merge_runs_with_images(messages):
        pictures = _encoded(message)
        if not pictures:
            out.append({k: v for k, v in message.items() if k != "images"})
            continue
        parts = [{"type": "text", "text": message.get("content", "")}]
        parts.extend({"type": "image_url",
                      "image_url": {"url": f"data:{kind};base64,{data}"}}
                     for data, kind in pictures)
        out.append({"role": message["role"], "content": parts})
    return out


def _gemini_parts(message: dict) -> list:
    """One Gemini `parts` list: the images it carries, then its text."""
    parts = [{"inline_data": {"mime_type": kind, "data": data}}
             for data, kind in _encoded(message)]
    parts.append({"text": message.get("content", "")})
    return parts


def _cached_system(system: str) -> list:
    """The system prompt as one cacheable block.

    Anthropic renders `tools` -> `system` -> `messages`, so a breakpoint on the
    last system block covers the tool schemas as well - which is where two
    thirds of the fixed cost is. One breakpoint, both halves.
    """
    return [{"type": "text", "text": system, "cache_control": dict(_CACHE_BREAKPOINT)}]


def _anthropic_messages(conversation: list) -> list:
    """Anthropic's messages, with any images as blocks ahead of the text.

    Images first: that is the documented placement, and a question reads as a
    question about the picture above it rather than about nothing yet seen.
    A message with no image keeps its plain string content, so the ordinary
    request is byte for byte what it was before images existed.
    """
    out = []
    for message in merge_runs_with_images(conversation):
        pictures = _encoded(message)
        if not pictures:
            out.append({k: v for k, v in message.items() if k != "images"})
            continue
        blocks = [{"type": "image",
                   "source": {"type": "base64", "media_type": kind, "data": data}}
                  for data, kind in pictures]
        blocks.append({"type": "text", "text": message.get("content", "")})
        out.append({"role": message["role"], "content": blocks})
    return out


def _cache_tail(conversation: list) -> list:
    """Mark the end of the conversation so far as a second read point.

    The system prefix alone leaves the growing half uncached, and the growing
    half is what a tool loop re-sends sixteen times. This is the documented
    multi-turn placement: a breakpoint on the last block of the most recently
    appended turn, so the next request reads everything before it.

    The list is rebuilt rather than mutated - `merge_runs` hands back fresh
    dicts, but the caller's `messages` must not grow an Anthropic-shaped
    content block either way (invariant 5.3: history is plain text).
    """
    if not conversation:
        return conversation
    marked = list(conversation)
    last = dict(marked[-1])
    content = last.get("content")
    if isinstance(content, list) and content:
        # Already blocks, because the message carries an image. The breakpoint
        # goes on the final block, which is the text - marking the image would
        # leave the question it belongs to outside the cached prefix.
        blocks = [dict(b) for b in content]
        blocks[-1] = {**blocks[-1], "cache_control": dict(_CACHE_BREAKPOINT)}
        last["content"] = blocks
        marked[-1] = last
        return marked
    if not isinstance(content, str) or not content:
        return conversation          # not a shape this knows how to mark
    last["content"] = [{"type": "text", "text": content,
                        "cache_control": dict(_CACHE_BREAKPOINT)}]
    marked[-1] = last
    return marked


# ---------------------------------------------------------------------------
# what a provider said when it refused
# ---------------------------------------------------------------------------
#
# An API key is the thing that goes wrong most often here, and it is also the
# thing this used to be worst at reporting. `raise_for_status` gives the status
# line and discards the body, so "Incorrect API key provided: sk-proj-…" - which
# names the key and links the page to fix it - became "401 Client Error:
# Unauthorized". The streaming path did keep the body and then cut it at 400
# characters, which is enough for a short message and not for a long one, and
# `/connect` cut whatever survived that to 160.
#
# All three hosted APIs answer an error the same way, so one reader serves all
# of them:
#
#   Anthropic  {"type": "error", "error": {"type": …, "message": …}}
#   OpenAI     {"error": {"message": …, "type": …, "code": …}}
#   Gemini     {"error": {"code": …, "message": …, "status": …}}

ERROR_DETAIL_CHARS = 2000       # a message the provider wrote: show it whole
RAW_DETAIL_CHARS = 400          # an HTML page nobody wrote for a person: show a little

_TAGS = re.compile(r"<[^>]+>")
_TITLE = re.compile(r"<title[^>]*>(.*?)</title>", re.I | re.DOTALL)


def _error_detail(response, limit: int = ERROR_DETAIL_CHARS) -> str:
    """The readable part of a failed response's body.

    Two very different things arrive here and they get different room. A
    provider's own error message is a sentence written to be read, and is worth
    every character - that is the one that was being cut. A 502 page from a
    proxy in front of the API is markup, repeated boilerplate and no
    information beyond its title, and printing all of it would bury the request
    that failed under thirty lines of nothing.
    """
    try:
        body = response.text or ""
    except Exception:
        return ""

    detail = ""
    try:
        payload = json.loads(body)
    except (ValueError, TypeError):
        payload = None

    if isinstance(payload, dict):
        error = payload.get("error")
        if isinstance(error, dict):
            detail = str(error.get("message") or "").strip()
            label = error.get("code") or error.get("type") or error.get("status") or ""
            if detail and label:
                detail = f"{detail} [{label}]"
        elif isinstance(error, str):
            detail = error.strip()
        if not detail:
            for key in ("message", "detail", "error_description"):
                value = payload.get(key)
                if isinstance(value, str) and value.strip():
                    detail = value.strip()
                    break
    if detail:
        return _cut(detail, limit)

    # Not JSON, or JSON with nothing named in it. The title of an error page is
    # usually the whole of what it has to say ("502 Bad Gateway"), so it leads.
    title = _TITLE.search(body)
    stripped = " ".join(_TAGS.sub(" ", body).split())
    if title:
        heading = " ".join(title.group(1).split())
        rest = stripped[len(heading):].strip() if stripped.startswith(heading) else stripped
        return _cut(f"{heading} - {rest}" if rest else heading, RAW_DETAIL_CHARS)
    return _cut(stripped, RAW_DETAIL_CHARS)


def _cut(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    return text[:limit].rstrip() + f"… (cut from {len(text)} characters)"


def _key_hint(provider, status: int) -> str:
    """The sentence that turns a status code into something to actually do."""
    if status in (401, 403):
        where = " or ".join(provider.key_env) if provider.key_env else "the API key"
        return (f"\n  This is an API key problem. The key came from "
                f"{provider.key_source or 'nowhere - none is set'}; set {where} in "
                f"the environment, or run /connect to paste one. "
                f"/connect forget {provider.name} deletes a saved key.")
    if status == 429:
        return ("\n  Rate limited, or the account is out of credit - the message "
                "above says which. Waiting fixes the first; only the provider's "
                "billing page fixes the second.")
    if status == 404:
        return (f"\n  Check the model id: /models lists what {provider.label} "
                f"actually offers.")
    return ""


def _as_stream(make_chunks):
    """Turn a blocking generator into an async one, off the event loop.

    Without this the spinner would freeze and the tokens-per-second counter
    would stop while the reply streams in.
    """
    async def stream():
        loop = asyncio.get_running_loop()
        queue: asyncio.Queue = asyncio.Queue()
        done = object()
        abandoned = threading.Event()

        def hand_over(item) -> None:
            try:
                loop.call_soon_threadsafe(queue.put_nowait, item)
            except RuntimeError:
                pass                  # the loop is gone, and so is the reader

        def worker():
            chunks = make_chunks()
            try:
                for item in chunks:
                    if abandoned.is_set():
                        break
                    hand_over(item)
            except BaseException as error:               # noqa: BLE001 - re-raised below
                hand_over(error)
            finally:
                # Closing the generator is what closes the request under it. A
                # reply stopped with Ctrl+C would otherwise be read to its end
                # by a thread nobody is listening to, and paid for.
                close = getattr(chunks, "close", None)
                if close is not None:
                    try:
                        close()
                    except Exception:
                        pass
                hand_over(done)

        threading.Thread(target=worker, daemon=True).start()
        try:
            while True:
                item = await queue.get()
                if item is done:
                    return
                if isinstance(item, BaseException):
                    raise item
                yield item
        finally:
            abandoned.set()

    return stream()


# ---------------------------------------------------------------------------
# providers
# ---------------------------------------------------------------------------

class Provider:
    name = ""
    label = ""
    key_env: tuple = ()
    key_help = ""
    default_base_url = ""
    needs_key = True
    # True for a provider that runs the agent loop itself, somewhere else, and
    # only calls back for tools - Attacca. `app` hands such a turn to the
    # provider whole instead of driving `chat_turn` against it.
    drives_turns = False
    # True where the credential comes from pairing with a code rather than
    # from a key someone pastes - `/connect` shows the code instead of asking.
    pairs = False

    def __init__(self, settings: dict | None = None):
        self.settings = settings or {}

    # Whether this provider takes tool schemas over its own API. Ollama stays
    # False on purpose: the text <tool_call> protocol and its JSON repair are
    # what make small local models usable, and nothing here should disturb them.
    supports_native_tools = False

    def encode_tools(self, schemas: list) -> list:
        """Reshape `toolspec.native_schema()` into this provider's wire format."""
        raise NotImplementedError

    # -- configuration -----------------------------------------------------

    @property
    def api_key(self) -> str:
        for variable in self.key_env:
            value = os.environ.get(variable)
            if value:
                return value.strip()
        return str(self.settings.get("api_key") or "").strip()

    @property
    def base_url(self) -> str:
        return str(self.settings.get("base_url") or self.default_base_url).rstrip("/")

    def sees_images(self) -> bool:
        """Whether this model can be sent an image at all.

        True for the hosted three: every current model of theirs accepts one,
        the list moves weekly, and when one does not the API says so plainly.
        Ollama overrides it, because there the answer is per model and nothing
        fails when it is no - see `OllamaProvider.sees_images`.
        """
        return True

    @property
    def model(self) -> str:
        return str(self.settings.get("model") or "")

    @property
    def key_source(self) -> str:
        for variable in self.key_env:
            if os.environ.get(variable):
                return f"${variable}"
        return "saved" if self.settings.get("api_key") else ""

    def ready(self, ask: bool = True) -> str:
        """"" when this provider can be used, otherwise what is missing.

        `ask=False` for a list drawn while someone waits: what is already
        known, without asking anything over the network.
        """
        if self.needs_key and not self.api_key:
            return f"no API key ({' or '.join(self.key_env)})"
        if not self.model:
            return "no model chosen"
        return ""

    # -- what a subclass implements ---------------------------------------

    def list_models(self) -> list:
        """[{"name": ..., "detail": ...}], newest/most useful first."""
        raise NotImplementedError

    def stream(self, messages: list, max_tokens: int | None = None):
        raise NotImplementedError

    # -- shared helpers ----------------------------------------------------

    def _failed(self, response) -> str:
        """Why a request was refused, in the words the provider used."""
        detail = _error_detail(response)
        return (f"{self.label} returned HTTP {response.status_code}"
                + (f": {detail}" if detail else "")
                + _key_hint(self, response.status_code)
                + self._failed_hint(response.status_code))

    def _refused(self, response) -> ProviderError:
        return ProviderError(self._failed(response), response.status_code,
                             retry_after(getattr(response, "headers", None) or {}))

    # -- how much room, and how hard --------------------------------------

    # The levels `/effort` offers, in this provider's own words and in the
    # order they are offered. Empty where there is no such control.
    effort_levels: tuple = ()

    @property
    def effort(self) -> str:
        """The level chosen with `/effort`, or "" - the model's own default.

        Kept per provider, not as one setting, because the words differ: a
        level one API takes is a 400 from the next.
        """
        return str(self.settings.get("effort") or "").strip().lower()

    def wants_effort(self, max_tokens: int | None) -> str:
        """The level to send with this request, or "".

        Only a turn's request carries it. A short side call - a title, a yes or
        no, a summary - is sent with its own `max_tokens`, and a model told to
        think hard about a six-token answer spends the six on thinking.
        """
        return self.effort if max_tokens is None else ""

    def window_limit(self) -> int:
        """How much this model takes in, as the provider reports it. 0: unknown.

        Asked once per model and remembered, including a failure: a provider
        that will not say now will not say on the next request either.
        """
        key = (self.name, self.base_url, self.model)
        if key not in _windows:
            try:
                _windows[key] = int(self._ask_window() or 0)
            except Exception:
                _windows[key] = 0
        return _windows[key]

    def _ask_window(self) -> int:
        return 0

    def _note_window(self, model: str, tokens) -> None:
        """Remember a limit a model listing happened to carry."""
        try:
            if model and int(tokens or 0) > 0:
                _windows[(self.name, self.base_url, model)] = int(tokens)
        except (TypeError, ValueError):
            pass

    def _failed_hint(self, status: int) -> str:
        if status == 400 and self.effort:
            return (f" (/effort is set to {self.effort} for {self.label}; "
                    f"/effort default stops sending it)")
        return ""

    def _get_json(self, url: str, headers: dict, timeout: float = 30) -> dict:
        response = _requests().get(url, headers=headers, timeout=timeout)
        # Not `raise_for_status`, which reports the status line and throws the
        # body away - and the body is the whole of what a person needs here.
        # This is the call `/connect` and `/models` make, so it is the first
        # place a wrong API key shows up, and it used to show up as
        # "401 Client Error: Unauthorized" with no mention of a key at all.
        if response.status_code >= 400:
            raise self._refused(response)
        try:
            return response.json()
        except ValueError as error:
            raise RuntimeError(f"{self.label} sent something that is not JSON "
                               f"({error}): {_error_detail(response, 400)}")

    def _post_sse(self, url: str, headers: dict, payload: dict):
        response = _requests().post(url, headers=headers,
                                    data=json.dumps(payload).encode("utf-8"),
                                    stream=True, timeout=HTTP_TIMEOUT)
        if response.status_code >= 400:
            raise self._refused(response)
        return response


# What each hosted model says it takes in, keyed by (provider, base_url,
# model) for the reason the capability cache below is keyed by host.
_windows: dict = {}

# How far a model to be asked about its window may hold up a turn. It is asked
# once, before the first request needs the number.
WINDOW_TIMEOUT = 5


# What each local model says it can do, asked once per model. `ollama.show`
# is a local call, but the prompt is rebuilt often enough that asking every
# time would be wasteful, and a daemon that is down must not stall startup.
# Keyed by (host, model): the same model name on another machine is another
# model, and answering from a cache filled against localhost is how the
# harness would decide a model cannot do something it can.
_ollama_capability_lists: dict = {}
_ollama_unanswered: set = set()         # keys above holding [] because nothing answered
# False while start-up draws the first prompt: what the daemon has not said yet
# is then taken as unknown, and asked behind that prompt (`app._start_behind`).
ask_daemon = True


# Seconds a daemon on this machine gets to take a connection. One that is there
# does at once; for a closed port Windows tries again for two seconds first.
LOCAL_CONNECT_TIMEOUT = 0.5


def ollama_client(host: str = "", timeout: float | None = None):
    """A synchronous Ollama client pointed at `host`.

    One place that knows how to build one, because three callers used to reach
    for `ollama.Client()` with no host at all - so pointing the harness at
    another machine moved the chat and left the model list, the capability
    probe and the summariser's sizing behind, talking to localhost.
    """
    import ollama
    arguments = {}
    if host:
        arguments["host"] = host
    if timeout is not None:
        import httpx
        from urllib.parse import urlsplit
        name = urlsplit(host if "//" in host else f"//{host}").hostname
        near = name in ("localhost", "127.0.0.1", "::1")
        arguments["timeout"] = httpx.Timeout(
            timeout, connect=min(timeout, LOCAL_CONNECT_TIMEOUT) if near else timeout)
    return ollama.Client(**arguments)


def ollama_request(model: str, messages: list, max_tokens: int | None = None) -> dict:
    """The body of one streamed chat request, with the settings that shape it.

    An option left unset is left out rather than sent as a default of ours: the
    model's Modelfile has its own temperature, and overriding it with a number
    nobody chose would change every model's behaviour behind the person's back.
    """
    from aetheris import config
    options = {"num_ctx": chosen_window("ollama", model) or config.NUM_CTX,
               "num_predict": token_budget(max_tokens)}
    if config.OLLAMA_TEMPERATURE is not None:
        options["temperature"] = float(config.OLLAMA_TEMPERATURE)
    if config.OLLAMA_SEED is not None:
        options["seed"] = int(config.OLLAMA_SEED)
    request = {"model": model, "messages": messages, "stream": True, "options": options}
    keep_alive = str(config.OLLAMA_KEEP_ALIVE or "").strip()
    if keep_alive:
        # A bare number is seconds, and the server reads it only as a number:
        # as a string "-1" is a duration without a unit, and is refused.
        try:
            request["keep_alive"] = int(keep_alive)
        except ValueError:
            request["keep_alive"] = keep_alive
    return request


def _refused_connection(error: BaseException) -> bool:
    """Whether nothing was listening: the daemon is off, not busy or slow.

    The async client hands httpx's own words up from a streamed request - "All
    connection attempts failed" - and the sync one says "Failed to connect to
    Ollama". Either way retrying in a second will not start it.
    """
    try:
        import httpx
        if isinstance(error, httpx.ConnectError):
            return True
    except ImportError:
        pass
    return isinstance(error, ConnectionRefusedError) or (
        isinstance(error, ConnectionError) and "Failed to connect to Ollama" in str(error))


def _connect_timed_out(error: BaseException) -> bool:
    """Whether the connection itself was never made in time.

    Windows does not refuse a closed localhost port at once: it retries the
    connection for about two seconds first, so the short probe below gives up
    before the refusal arrives and sees a connect timeout instead. A timeout
    while *connecting* - not while waiting for an answer - is nothing
    listening there as far as this probe can tell.
    """
    try:
        import httpx
        return isinstance(error, httpx.ConnectTimeout)
    except ImportError:
        return False


# host -> (when, installed names or None when the daemon did not answer).
# `ready()` is asked while a person types `/connect ` and the menu redraws, so
# the answer is reused for a few seconds rather than fetched per keystroke.
_ollama_installed: dict = {}
_INSTALLED_TTL = 5.0


def _installed_ollama_models(host: str):
    """Names Ollama has pulled, None if it is not answering, "" if unknown."""
    import time as _time
    cached = _ollama_installed.get(host)
    if cached and _time.monotonic() - cached[0] < _INSTALLED_TTL:
        return cached[1]
    try:
        listing = ollama_client(host, timeout=1.5).list()
        entries = listing.get("models", []) if isinstance(listing, dict) \
            else getattr(listing, "models", [])
        names = set()
        for entry in entries:
            name = entry.get("model", entry.get("name")) if isinstance(entry, dict) \
                else getattr(entry, "model", None)
            if name:
                names.add(str(name))
        found = names
    except Exception as error:
        # Only "nothing is listening" is worth saying. Anything else - an old
        # daemon, a proxy that answers oddly - is not proof the model is gone,
        # and calling it unready would block a model that works.
        found = None if _refused_connection(error) or _connect_timed_out(error) else ""
    _ollama_installed[host] = (_time.monotonic(), found)
    return found


def ollama_model_problem(model: str, host: str = "", ask: bool = True) -> str:
    """"" when `model` is pulled and the daemon answers, otherwise what is wrong.

    `ask=False` goes by the last answer the daemon gave, however old, and
    says nothing is wrong when there has been none: `/connect`'s lists used
    to wait up to 1.5s on a slow or absent daemon before they were drawn.
    """
    if ask and ask_daemon:
        installed = _installed_ollama_models(host)
    else:
        installed = (_ollama_installed.get(host) or (0, ""))[1]
    if installed is None:
        return f"Ollama is not running at {host or 'http://127.0.0.1:11434'}"
    if installed == "" or not model:
        return ""
    wanted = model if ":" in model else f"{model}:latest"
    if model in installed or wanted in installed:
        return ""
    others = f", or /model to pick one you have ({_some(installed)})" if installed else ""
    return f"{model} is not pulled - run: ollama pull {model}{others}"


def _some(names, shown: int = 3) -> str:
    names = sorted(names)
    return ", ".join(names[:shown]) + (f" +{len(names) - shown}" if len(names) > shown else "")


def ollama_needs_pull(model: str, host: str = "") -> bool:
    """True only when the daemon answered and the model is not among its own.

    Not "is not ready": a daemon that is off, or one that would not list, is
    not a model that a download would fix.
    """
    installed = _installed_ollama_models(host)
    if not model or not isinstance(installed, set):
        return False
    wanted = model if ":" in model else f"{model}:latest"
    return model not in installed and wanted not in installed


def ollama_pull(model: str, host: str = "", progress=None) -> str:
    """Download `model` into the daemon at `host`. "" when done, else the problem.

    `progress(status, completed, total)` is called for each event the daemon
    streams back; `completed` and `total` are bytes, 0 when it does not say.
    Ctrl+C is left to the caller - a download nobody wants any more is theirs
    to stop. The cached answers about this model are dropped either way, so the
    next question about it asks the daemon again.
    """
    try:
        for event in ollama_client(host).pull(model, stream=True):
            if progress is None:
                continue
            get = event.get if isinstance(event, dict) else (
                lambda key, default=None: getattr(event, key, default))
            progress(str(get("status", "") or ""), int(get("completed", 0) or 0),
                     int(get("total", 0) or 0))
        problem = ""
    except KeyboardInterrupt:
        raise
    except Exception as error:
        if _refused_connection(error) or _connect_timed_out(error):
            problem = f"Ollama is not running at {host or 'http://127.0.0.1:11434'}"
        else:
            problem = str(getattr(error, "error", "") or error) or type(error).__name__
    finally:
        _ollama_installed.pop(host, None)
        _ollama_capability_lists.pop((host, model), None)
        _ollama_think_lists.pop((host, model), None)
    return problem


def ollama_not_running(host: str = "") -> str:
    """What to do when nothing answers at the Ollama address."""
    where = host or "http://127.0.0.1:11434"
    return (f"Ollama is not running at {where}.\n"
            f"Start it - `ollama serve` in another terminal, or open the Ollama "
            f"app - and send the message again. Not installed: "
            f"https://ollama.com/download\n"
            f"Or /connect to a hosted provider instead.")


def ollama_supports_tools(model: str, host: str = "") -> bool:
    """Whether this local model was built with a tool-calling template.

    Ollama reports it outright, and it is worth asking: a model whose template
    cannot format a tool call will simply never make one, while a model that
    can is more accurate through that interface than through text. Models
    differ - of the twenty installed here, five have no tool support at all -
    so this is per model, not per provider.

    Anything that goes wrong means no: the text protocol works everywhere, so
    falling back to it is always safe.
    """
    return "tools" in ollama_capabilities(model, host)


def ollama_capabilities(model: str, host: str = "") -> list:
    """What Ollama says this local model can do, or [] if it will not say.

    Cached per (host, model) for the reason `ollama_supports_tools` gives: the
    same name on another machine is another model, and an answer from the wrong
    cache is how the harness decides a model cannot do something it can.
    """
    if not model:
        return []
    key = (host, model)
    if key in _ollama_capability_lists:
        return _ollama_capability_lists[key]
    if not ask_daemon:
        return []                   # not kept: nobody was asked
    found = []
    try:
        shown = ollama_client(host, timeout=2.0).show(model)
        found = list((shown.get("capabilities") if isinstance(shown, dict)
                      else getattr(shown, "capabilities", None)) or [])
    except Exception as error:
        found = []
        _ollama_unanswered.add(key)
        if _refused_connection(error) or _connect_timed_out(error):
            # Start-up asks what is installed next: not to be waited for twice.
            _ollama_installed[host] = (time.monotonic(), None)
    _ollama_capability_lists[key] = found
    return found


def forget_unanswered() -> None:
    """Ask again about the models whose daemon did not answer the last time.

    Between turns only: the answer picks the tool protocol, which must not
    change under a turn. Kept for good, one slow start left a model that calls
    tools natively on the text protocol for the rest of the session.
    """
    while _ollama_unanswered:
        _ollama_capability_lists.pop(_ollama_unanswered.pop(), None)


_ollama_think_lists: dict = {}


def ollama_think_values(model: str, host: str = ""):
    """The `think` values this model takes (`thinking.values` from /api/show),
    or None when Ollama does not say - older servers list none.

    Asked over HTTP: the ollama client's `show()` drops fields it does not
    know, and this is one of them. Cached like `ollama_capabilities`.
    """
    if not model:
        return None
    key = (host, model)
    if key not in _ollama_think_lists:
        try:
            # shortcut: the client's own httpx session, so host and headers match;
            # use show() once the ollama package keeps `thinking`.
            reply = ollama_client(host, timeout=2.0)._client.post("/api/show", json={"model": model})
            if reply.status_code != 200:
                return None             # not an answer: asked again next time
            thinking = reply.json().get("thinking")
        except Exception:
            return None
        listed = thinking.get("values") if isinstance(thinking, dict) else None
        _ollama_think_lists[key] = listed if isinstance(listed, list) and listed else None
    return _ollama_think_lists[key]


def ollama_vision_models(host: str = "") -> list:
    """Installed local models that report `vision`, so a refusal can name one."""
    try:
        listed = ollama_client(host, timeout=2.0).list()
    except Exception:
        return []
    # The client hands back a typed response on some versions and a plain dict
    # on others, and the same is true of each entry - so both are read, the way
    # `ollama_capabilities` reads `show()`.
    entries = (listed.get("models") if isinstance(listed, dict)
               else getattr(listed, "models", None)) or []
    names = []
    for entry in entries:
        if isinstance(entry, dict):
            name = entry.get("model") or entry.get("name") or ""
        else:
            name = getattr(entry, "model", "") or getattr(entry, "name", "") or ""
        if name and "vision" in ollama_capabilities(name, host):
            names.append(name)
    return names


def _ollama_messages(messages: list) -> list:
    """The conversation with image paths turned into what Ollama wants.

    Ollama's own wire format already carries images beside the text, under the
    same key name this harness stores them under - so this swaps paths for
    base64 and changes nothing else. Messages with no image are handed back
    untouched, which is all of them in the ordinary case.
    """
    if not has_images(messages):
        return messages
    out = []
    for message in messages:
        encoded = [data for data, _kind in _encoded(message)]
        if encoded:
            out.append({**{k: v for k, v in message.items() if k != "images"},
                        "images": encoded})
        else:
            out.append({k: v for k, v in message.items() if k != "images"})
    return out


def _ollama_calls(message):
    """Tool calls out of one Ollama chunk, however the client wrapped them.

    Ollama sends a call whole and has already parsed its arguments, so there
    is nothing to accumulate. The client returns pydantic objects rather than
    plain dicts, and older versions returned dicts, so both are read here.
    """
    raw = (message.get("tool_calls") if isinstance(message, dict)
           else getattr(message, "tool_calls", None)) or []
    events = []
    for call in raw:
        function = (call.get("function") if isinstance(call, dict)
                    else getattr(call, "function", None)) or {}
        name = (function.get("name") if isinstance(function, dict)
                else getattr(function, "name", "")) or ""
        arguments = (function.get("arguments") if isinstance(function, dict)
                     else getattr(function, "arguments", None))
        if isinstance(arguments, str):
            try:
                arguments = json.loads(arguments)
            except json.JSONDecodeError:
                arguments = {}
        if not name:
            continue
        events.append({"tool_call": {
            "name": name, "id": "",
            "arguments": dict(arguments) if isinstance(arguments, dict) else {}}})
    return events


_BROKEN_CALL = re.compile(r'invalid arguments in call to tool "([^"]*)"')


def _ollama_broken_call(error: BaseException) -> list:
    """The events for a call whose arguments Ollama could not parse; [] otherwise.

    Ollama parses a native call's arguments itself, and when they are not JSON
    it ends the stream with an error line. That is the model's mistake, the same
    as broken arguments any other provider hands over, so it goes back to the
    model as a call that could not be read - not out of the turn as an error.
    """
    reason = str(getattr(error, "error", "") or "")
    found = _BROKEN_CALL.search(reason)
    if not found:
        return []
    return [{"tool_call": {"name": found.group(1), "id": "", "arguments": {},
                           "error": " ".join(reason.split())}},
            {"done": True, "prompt_tokens": 0, "completion_tokens": 0,
             "total_seconds": 0.0, "eval_seconds": 0.0}]


# (host, thread) -> (event loop, ollama.AsyncClient). Not keyed by the loop: a
# client holds its loop, so a table of loops never let one go, and every
# sub-agent's loop left a client and its sockets behind. Per thread, so
# sub-agents running side by side do not keep replacing each other's.
_ollama_async_clients: dict = {}


class OllamaProvider(Provider):
    name = "ollama"
    label = "Ollama"
    needs_key = False
    key_help = "Runs locally - no API key needed."

    @property
    def model(self) -> str:
        # Someone who never runs /connect keeps the model from config.py.
        from aetheris import config
        return str(self.settings.get("model") or config.MODEL or "")

    @property
    def host(self) -> str:
        """Where the daemon is, most explicit first.

        A `base_url` saved by `/connect` is the narrowest instruction, then
        `OLLAMA_HOST` changed with `/set`, then the environment variable the
        Ollama tools themselves read, then the default. The setting is checked
        against its default rather than for emptiness so that leaving it alone
        does not silently override a `$OLLAMA_HOST` somebody already relies on.
        """
        from aetheris import config
        saved = str(self.settings.get("base_url") or "").strip()
        if saved:
            return saved.rstrip("/")
        chosen = str(config.OLLAMA_HOST or "").strip()
        default = config.defaults().get("OLLAMA_HOST", "")
        if chosen and chosen != default:
            return chosen.rstrip("/")
        return (os.environ.get("OLLAMA_HOST") or chosen or default).strip().rstrip("/")

    def ready(self, ask: bool = True) -> str:
        """Also asks the daemon: a model name is not a model until it is pulled.

        Without this, `/connect` and the startup panel said a model was
        connected that had never been downloaded, or had been removed since,
        and the first sign of it was a failed reply.
        """
        return super().ready() or ollama_model_problem(self.model, self.host, ask)

    @property
    def supports_native_tools(self) -> bool:
        """Unlike the hosted providers, this depends on the model, not the API."""
        return ollama_supports_tools(self.model, self.host)

    def sees_images(self) -> bool:
        """Whether this local model was built to take an image.

        Ollama reports it in the same `capabilities` list that says whether the
        model can call a tool. Worth asking, because unlike the hosted APIs
        nothing here fails: an image sent to a model without `vision` is
        dropped on the way in, and the model then answers about the sentence
        alone - confidently, and about a picture it never saw. A wrong answer
        with no error in it is the worst outcome available.
        """
        return "vision" in ollama_capabilities(self.model, self.host)

    # Ollama's `think`: what this model takes, as its `/api/show` lists it -
    # off and on for most thinking models, named levels for a few. An Ollama
    # too old to list them gets every name; one a model lacks is answered at
    # its default rather than refused.
    @property
    def effort_levels(self) -> tuple:
        values = ollama_think_values(self.model, self.host)
        if values is None:
            return ("off", "on", "low", "medium", "high")
        names = [("on" if value else "off") if isinstance(value, bool) else str(value)
                 for value in values]
        return () if names == ["off"] else tuple(dict.fromkeys(names))

    def thinks(self) -> bool:
        return "thinking" in ollama_capabilities(self.model, self.host)

    def think_value(self, max_tokens: int | None = None):
        """`think` for this request, or None to leave it out.

        Never sent to a model without the capability: Ollama refuses the whole
        request with "does not support thinking", even for `false`.
        """
        level = self.wants_effort(max_tokens)
        # A level saved for another model this one does not take: its default.
        if not level or not self.thinks() or level not in self.effort_levels:
            return None
        return {"off": False, "on": True}.get(level, level)

    def encode_tools(self, schemas: list) -> list:
        # Ollama takes OpenAI's shape.
        return [{"type": "function",
                 "function": {"name": s["name"], "description": s["description"],
                              "parameters": s["input_schema"]}} for s in schemas]

    def _client(self):
        """One client per daemon and event loop, kept for the requests after.

        A new one per request loaded the CA certificates and opened a fresh
        connection every time - ten times in a turn of tool calls - and was
        never closed. Per loop, because a connection pooled in one
        `asyncio.run` cannot be used from the next.
        """
        import ollama
        loop = asyncio.get_running_loop()
        slot = (self.host, threading.get_ident())
        kept = _ollama_async_clients.get(slot)
        if kept is None or kept[0] is not loop:
            for gone in [k for k, (owner, _) in list(_ollama_async_clients.items())
                         if owner.is_closed()]:
                _ollama_async_clients.pop(gone, None)     # a finished sub-agent's
            kept = _ollama_async_clients[slot] = (
                loop, ollama.AsyncClient(host=self.host) if self.host else ollama.AsyncClient())
        return kept[1]

    def list_models(self) -> list:
        listing = ollama_client(self.host).list()
        entries = listing.get("models", []) if isinstance(listing, dict) \
            else getattr(listing, "models", [])
        models = []
        for entry in entries:
            name = entry.get("model", entry.get("name")) if isinstance(entry, dict) \
                else getattr(entry, "model", None)
            size = entry.get("size", 0) if isinstance(entry, dict) else getattr(entry, "size", 0)
            if not name:
                continue
            detail = f"{size / 1024 ** 3:.1f}GB" if size >= 1024 ** 3 else \
                (f"{size / 1024 ** 2:.0f}MB" if size else "")
            models.append({"name": name, "detail": detail})
        return models

    async def stream(self, messages: list, max_tokens: int | None = None,
                     tools: list | None = None):
        request = ollama_request(self.model, _ollama_messages(
            tool_turns(messages, "ollama") if tools else messages), max_tokens)
        if tools:
            request["tools"] = self.encode_tools(tools)
        think = self.think_value(max_tokens)
        if think is not None:
            request["think"] = think
        try:
            response = await self._client().chat(**request)
            first = await anext(aiter(response), None)
        except Exception as error:
            broken = _ollama_broken_call(error)
            if broken:
                for event in broken:
                    yield event
                return
            if _refused_connection(error):
                raise ProviderError(ollama_not_running(self.host)) from None
            if getattr(error, "status_code", 0) == 404 and ollama_needs_pull(self.model, self.host):
                # Ollama's own words were "try pulling it first (status code:
                # 404)" - nothing about the models already there to switch to.
                raise ProviderError(ollama_model_problem(self.model, self.host),
                                    status=404) from None
            raise
        if first is None:
            return

        async def chunks():
            yield first
            try:
                async for later in response:
                    yield later
            except Exception as error:
                broken = _ollama_broken_call(error)
                if not broken:
                    raise
                for event in broken:
                    # Not a chunk: the loop below passes these through as they are.
                    yield {"_event": event}

        async for chunk in chunks():
            if isinstance(chunk, dict) and "_event" in chunk:
                yield chunk["_event"]
                continue
            message = chunk.get("message") or {}
            text = message.get("content", "") or ""
            thinking = message.get("thinking", "") or ""
            if thinking:
                yield {"thinking": thinking}
            if text:
                yield {"text": text}
            for call in _ollama_calls(message):
                yield call
            if chunk.get("done"):
                yield {"done": True,
                       "prompt_tokens": chunk.get("prompt_eval_count", 0) or 0,
                       "completion_tokens": chunk.get("eval_count", 0) or 0,
                       "total_seconds": (chunk.get("total_duration", 0) or 0) / 1e9,
                       "eval_seconds": (chunk.get("eval_duration", 0) or 0) / 1e9,
                       "cut": chunk.get("done_reason") == "length"}


class AnthropicProvider(Provider):
    name = "anthropic"
    label = "Anthropic"
    key_env = ("ANTHROPIC_API_KEY",)
    key_help = "console.anthropic.com -> API keys"
    default_base_url = "https://api.anthropic.com"
    api_version = "2023-06-01"
    supports_native_tools = True

    def encode_tools(self, schemas: list) -> list:
        # The canonical shape is already Anthropic's, so this is a copy rather
        # than a translation - kept explicit so the three stay symmetrical.
        return [{"name": s["name"], "description": s["description"],
                 "input_schema": s["input_schema"]} for s in schemas]

    def _headers(self) -> dict:
        return {"x-api-key": self.api_key,
                "anthropic-version": self.api_version,
                "content-type": "application/json"}

    effort_levels = ("low", "medium", "high", "xhigh", "max")

    def list_models(self) -> list:
        data = self._get_json(f"{self.base_url}/v1/models?limit=100", self._headers())
        for item in data.get("data", []):
            self._note_window(item.get("id"), item.get("max_input_tokens"))
        return [{"name": item["id"], "detail": item.get("display_name", "")}
                for item in data.get("data", []) if item.get("id")]

    def _ask_window(self) -> int:
        item = self._get_json(f"{self.base_url}/v1/models/{self.model}",
                              self._headers(), timeout=WINDOW_TIMEOUT)
        return item.get("max_input_tokens") or 0

    def stream(self, messages: list, max_tokens: int | None = None,
               tools: list | None = None):
        system, conversation = split_system(messages)
        # Two of the four breakpoints: the end of the fixed prefix (tools and
        # system together - see `_cached_system`), and the end of the
        # conversation so far, which is what a tool loop re-sends every time.
        payload = {
            "model": self.model,
            # Anthropic requires max_tokens; it is a cap, not a target.
            "max_tokens": token_budget(max_tokens),
            "messages": _cache_tail(_anthropic_messages(conversation))
                        or [{"role": "user", "content": "."}],
            "stream": True,
        }
        if system:
            payload["system"] = _cached_system(system)
        if tools:
            payload["tools"] = self.encode_tools(tools)
        effort = self.wants_effort(max_tokens)
        if effort:
            payload["output_config"] = {"effort": effort}

        def chunks():
            response = self._post_sse(f"{self.base_url}/v1/messages",
                                      self._headers(), payload)
            prompt_tokens = completion_tokens = cached_tokens = 0
            stopped = ""
            pending = _PartialCalls()
            started = time.time()
            for _event, data in iter_sse(response):
                if not data.strip():
                    continue
                try:
                    event = json.loads(data)
                except json.JSONDecodeError:
                    continue
                if not isinstance(event, dict):
                    continue          # a bare value: nothing to read from it
                kind = event.get("type")
                if kind == "message_start":
                    usage = (event.get("message") or {}).get("usage") or {}
                    prompt_tokens = usage.get("input_tokens", 0) or 0
                    # `input_tokens` counts only what was NOT served from the
                    # cache, so the three are added up to get what the request
                    # actually carried - otherwise a working cache reads as a
                    # prompt that suddenly shrank.
                    cached_tokens = usage.get("cache_read_input_tokens", 0) or 0
                    prompt_tokens += cached_tokens + (
                        usage.get("cache_creation_input_tokens", 0) or 0)
                elif kind == "content_block_start":
                    block = event.get("content_block") or {}
                    if block.get("type") == "tool_use":
                        pending.start(event.get("index"), block.get("name", ""),
                                      block.get("id", ""))
                elif kind == "content_block_delta":
                    delta = event.get("delta") or {}
                    if delta.get("type") == "thinking_delta":
                        yield {"thinking": delta.get("thinking", "")}
                    elif delta.get("type") == "input_json_delta":
                        pending.feed(event.get("index"), delta.get("partial_json", ""))
                        yield pending.progress(event.get("index"))
                    elif delta.get("text"):
                        yield {"text": delta["text"]}
                elif kind == "content_block_stop":
                    finished = pending.take(event.get("index"))
                    if finished:
                        yield finished
                elif kind == "message_delta":
                    completion_tokens = (event.get("usage") or {}).get(
                        "output_tokens", completion_tokens) or completion_tokens
                    stopped = (event.get("delta") or {}).get("stop_reason") or stopped
                elif kind == "error":
                    detail = (event.get("error") or {}).get("message", "unknown error")
                    raise RuntimeError(f"Anthropic: {detail}")
            yield from pending.drain()      # a stream cut short still reports
            elapsed = time.time() - started
            yield {"done": True, "prompt_tokens": prompt_tokens,
                   "cut": stopped in ("max_tokens", "model_context_window_exceeded"),
                   "completion_tokens": completion_tokens, "cached_tokens": cached_tokens,
                   "total_seconds": elapsed, "eval_seconds": elapsed}

        return _as_stream(chunks)


class OpenAIProvider(Provider):
    name = "openai"
    label = "OpenAI"
    key_env = ("OPENAI_API_KEY",)
    key_help = "platform.openai.com -> API keys"
    default_base_url = "https://api.openai.com/v1"
    supports_native_tools = True

    def encode_tools(self, schemas: list) -> list:
        return [{"type": "function",
                 "function": {"name": s["name"], "description": s["description"],
                              "parameters": s["input_schema"]}} for s in schemas]

    def _headers(self) -> dict:
        return {"Authorization": f"Bearer {self.api_key}",
                "Content-Type": "application/json"}

    effort_levels = ("none", "minimal", "low", "medium", "high", "xhigh", "max")

    # OpenAI's own listing says nothing about the window. The servers that
    # speak its protocol often do, each under its own name for it.
    _WINDOW_KEYS = ("context_length", "context_window", "max_model_len",
                    "max_context_length")

    def _window_in(self, item: dict) -> int:
        for key in self._WINDOW_KEYS:
            if isinstance(item.get(key), int) and item[key] > 0:
                return item[key]
        return 0

    def list_models(self) -> list:
        data = self._get_json(f"{self.base_url}/models", self._headers())
        for item in data.get("data", []):
            if isinstance(item, dict):
                self._note_window(item.get("id"), self._window_in(item))
        names = sorted(item["id"] for item in data.get("data", []) if item.get("id"))
        return [{"name": name, "detail": ""} for name in names]

    def _ask_window(self) -> int:
        return self._window_in(self._get_json(f"{self.base_url}/models/{self.model}",
                                              self._headers(), timeout=WINDOW_TIMEOUT))

    def stream(self, messages: list, max_tokens: int | None = None,
               tools: list | None = None):
        payload = {
            "model": self.model,
            "messages": _openai_messages(messages, structured=bool(tools)),
            "stream": True,
            "stream_options": {"include_usage": True},
            "max_completion_tokens": token_budget(max_tokens),
        }
        if tools:
            payload["tools"] = self.encode_tools(tools)
        effort = self.wants_effort(max_tokens)
        if effort:
            payload["reasoning_effort"] = effort

        def chunks():
            try:
                response = self._post_sse(f"{self.base_url}/chat/completions",
                                          self._headers(), payload)
            except RuntimeError as error:
                # Older models and most OpenAI-compatible servers only know the
                # original parameter name.
                if "max_completion_tokens" not in str(error):
                    raise
                retry = dict(payload)
                retry["max_tokens"] = retry.pop("max_completion_tokens")
                response = self._post_sse(f"{self.base_url}/chat/completions",
                                          self._headers(), retry)

            prompt_tokens = completion_tokens = cached_tokens = 0
            cut = False
            pending = _PartialCalls()
            started = time.time()
            for _event, data in iter_sse(response):
                data = data.strip()
                if not data or data == "[DONE]":
                    continue
                try:
                    event = json.loads(data)
                except json.JSONDecodeError:
                    continue
                if not isinstance(event, dict):
                    continue          # a bare value: nothing to read from it
                if event.get("error"):
                    raise RuntimeError(f"OpenAI: {event['error'].get('message', 'error')}")
                usage = event.get("usage")
                if usage:
                    prompt_tokens = usage.get("prompt_tokens", prompt_tokens) or prompt_tokens
                    completion_tokens = usage.get("completion_tokens",
                                                  completion_tokens) or completion_tokens
                    # Caching here is automatic above a per-model minimum -
                    # there is nothing to send. Both spellings are read because
                    # the field moved between API surfaces, and an
                    # OpenAI-compatible server may report neither.
                    details = (usage.get("prompt_tokens_details")
                               or usage.get("input_tokens_details") or {})
                    if isinstance(details, dict):
                        cached_tokens = details.get("cached_tokens", cached_tokens) or cached_tokens
                for choice in event.get("choices") or []:
                    cut = cut or choice.get("finish_reason") == "length"
                    delta = choice.get("delta") or {}
                    if delta.get("reasoning_content"):
                        yield {"thinking": delta["reasoning_content"]}
                    if delta.get("content"):
                        yield {"text": delta["content"]}
                    for call in delta.get("tool_calls") or []:
                        # `index` is what ties the fragments of one call
                        # together; the id and name arrive only in the first.
                        key = call.get("index", 0)
                        function = call.get("function") or {}
                        pending.start(key, function.get("name", ""), call.get("id", ""))
                        pending.feed(key, function.get("arguments", ""))
                        yield pending.progress(key)
            # OpenAI marks the end with finish_reason rather than a per-call
            # stop event, so the calls are read out once the stream is over.
            yield from pending.drain()
            elapsed = time.time() - started
            yield {"done": True, "prompt_tokens": prompt_tokens, "cut": cut,
                   "completion_tokens": completion_tokens, "cached_tokens": cached_tokens,
                   "total_seconds": elapsed, "eval_seconds": elapsed}

        return _as_stream(chunks)


class GeminiProvider(Provider):
    name = "gemini"
    label = "Google"
    key_env = ("GEMINI_API_KEY", "GOOGLE_API_KEY")
    key_help = "aistudio.google.com -> Get API key"
    default_base_url = "https://generativelanguage.googleapis.com"
    supports_native_tools = True

    def encode_tools(self, schemas: list) -> list:
        """One declaration per tool, inside the single `tools` entry Gemini takes.

        Gemini validates the schema against its own OpenAPI subset and rejects
        a parameter object with nothing in it, so a tool that takes no
        arguments is declared without a schema at all.
        """
        declarations = []
        for schema in schemas:
            entry = {"name": schema["name"], "description": schema["description"]}
            parameters = schema["input_schema"]
            if parameters.get("properties"):
                entry["parameters"] = {
                    "type": "object",
                    "properties": parameters["properties"],
                }
                if parameters.get("required"):
                    entry["parameters"]["required"] = parameters["required"]
            declarations.append(entry)
        return [{"functionDeclarations": declarations}]

    def _headers(self) -> dict:
        return {"x-goog-api-key": self.api_key, "Content-Type": "application/json"}

    def list_models(self) -> list:
        data = self._get_json(f"{self.base_url}/v1beta/models?pageSize=200",
                              self._headers())
        models = []
        for item in data.get("models", []):
            name = str(item.get("name", "")).removeprefix("models/")
            methods = item.get("supportedGenerationMethods") or []
            if name and (not methods or "generateContent" in methods):
                models.append({"name": name, "detail": item.get("displayName", "")})
                self._note_window(name, item.get("inputTokenLimit"))
        return models

    # `thinkingLevel`, from Gemini 3 on. A 2.5 model takes only the older
    # `thinkingBudget` and refuses this with a 400 - which says so, and
    # `_failed_hint` adds how to stop sending it.
    effort_levels = ("minimal", "low", "medium", "high")

    def _ask_window(self) -> int:
        item = self._get_json(f"{self.base_url}/v1beta/models/{self.model}",
                              self._headers(), timeout=WINDOW_TIMEOUT)
        return item.get("inputTokenLimit") or 0

    def stream(self, messages: list, max_tokens: int | None = None,
               tools: list | None = None):
        system, conversation = split_system(messages)
        contents = [{"role": "model" if m["role"] == "assistant" else "user",
                     "parts": _gemini_parts(m)}
                    for m in merge_runs_with_images(conversation)]
        payload = {
            "contents": contents or [{"role": "user", "parts": [{"text": "."}]}],
            "generationConfig": {"maxOutputTokens": token_budget(max_tokens)},
        }
        effort = self.wants_effort(max_tokens)
        if effort:
            payload["generationConfig"]["thinkingConfig"] = {"thinkingLevel": effort.upper()}
        if system:
            payload["systemInstruction"] = {"parts": [{"text": system}]}
        if tools:
            payload["tools"] = self.encode_tools(tools)

        url = (f"{self.base_url}/v1beta/models/{self.model}"
               ":streamGenerateContent?alt=sse")

        def chunks():
            response = self._post_sse(url, self._headers(), payload)
            prompt_tokens = completion_tokens = cached_tokens = 0
            cut = False
            started = time.time()
            for _event, data in iter_sse(response):
                if not data.strip():
                    continue
                try:
                    event = json.loads(data)
                except json.JSONDecodeError:
                    continue
                if not isinstance(event, dict):
                    continue          # a bare value: nothing to read from it
                if event.get("error"):
                    raise RuntimeError(f"Gemini: {event['error'].get('message', 'error')}")
                usage = event.get("usageMetadata") or {}
                prompt_tokens = usage.get("promptTokenCount", prompt_tokens) or prompt_tokens
                completion_tokens = usage.get("candidatesTokenCount",
                                              completion_tokens) or completion_tokens
                # Implicit caching, on by default from 2.5 onwards; unlike
                # Anthropic, promptTokenCount already includes this.
                cached_tokens = usage.get("cachedContentTokenCount",
                                          cached_tokens) or cached_tokens
                for candidate in event.get("candidates") or []:
                    cut = cut or candidate.get("finishReason") == "MAX_TOKENS"
                    for part in (candidate.get("content") or {}).get("parts") or []:
                        call = part.get("functionCall")
                        if call and call.get("name"):
                            # Gemini sends a call whole, so there is nothing to
                            # accumulate and nothing that can arrive half-parsed.
                            arguments = call.get("args")
                            yield {"tool_call": {
                                "name": call["name"], "id": "",
                                "arguments": arguments if isinstance(arguments, dict) else {}}}
                            continue
                        text = part.get("text")
                        if not text:
                            continue
                        if part.get("thought"):
                            yield {"thinking": text}
                        else:
                            yield {"text": text}
            elapsed = time.time() - started
            yield {"done": True, "prompt_tokens": prompt_tokens, "cut": cut,
                   "completion_tokens": completion_tokens, "cached_tokens": cached_tokens,
                   "total_seconds": elapsed, "eval_seconds": elapsed}

        return _as_stream(chunks)


class AttaccaProvider(Provider):
    """An agent hosted on Attacca, driving this machine's tools. See attacca.py.

    Not a model: there is nothing here to send a conversation to. `model` is
    the name of the Attacca agent turns go to, and `stream` reads the reply of
    a turn `attacca.run_turn` already started.
    """
    name = "attacca"
    label = "Attacca"
    key_env = ("ATTACCA_CREDENTIAL",)
    key_help = "/connect attacca pairs this machine with a code - no key to paste"
    default_base_url = "wss://attacca.cc/api/zyris/v1/ws"
    drives_turns = True
    pairs = True

    @property
    def base_url(self) -> str:
        # The server is chosen the way the key is: environment first.
        return (os.environ.get("ATTACCA_SERVER_URL", "").strip()
                or super().base_url)

    def sees_images(self) -> bool:
        return False

    def ready(self, ask: bool = True) -> str:
        if not self.api_key:
            return "not paired (/connect attacca)"
        if not self.model:
            return "no agent chosen"
        return ""

    def list_models(self) -> list:
        from aetheris import attacca
        agents = attacca.link().call("attacca_api.list_agents", {}) or []
        return [{"name": agent.get("name") or agent.get("id", ""),
                 "detail": agent.get("model") or agent.get("description") or ""}
                for agent in agents if agent.get("id")]

    def stream(self, messages: list, max_tokens: int | None = None, **_):
        from aetheris import attacca
        return attacca.stream_segment()


PROVIDERS = {p.name: p for p in
             (OllamaProvider, AnthropicProvider, OpenAIProvider, GeminiProvider,
              AttaccaProvider)}


# ---------------------------------------------------------------------------
# what is connected
# ---------------------------------------------------------------------------

_state: dict = {}
_last_read: dict = {}       # the file as this process last read or wrote it: see `save_state`
_active: Provider | None = None
# A sub-agent's provider, for its context only (`for_agent`, `current`).
BOUND = contextvars.ContextVar("aetheris_provider", default=None)


def _read_file() -> dict | None:
    """`providers.json` as it is now; None when it is not there or does not read."""
    try:
        with open(CONFIG_PATH, "r", encoding="utf-8-sig") as handle:
            data = json.load(handle)
    except Exception:
        return None
    return data if isinstance(data, dict) else None


file_problem = ""               # what is wrong with the file as a whole, for start-up


def load_state(force: bool = False) -> dict:
    global _state, _last_read, file_problem
    if _state and not force:
        return _state
    data = _read_file()
    # Never copied for this, unlike the other files: it can hold keys, and one
    # that was taken out has to be gone.
    file_problem = ("" if data is not None or not os.path.exists(CONFIG_PATH) else
                    f"{CONFIG_PATH} cannot be read, so no provider or key in it is in use - "
                    "mend it, or /connect again")
    data = data or {}
    data.setdefault("active", "ollama")
    data.setdefault("providers", {})
    if not isinstance(data["providers"], dict):
        data["providers"] = {}
    _last_read = json.loads(json.dumps(data))       # with the defaults: they are nobody's choice
    # A key kept in the keyring is read back into memory here, so everything
    # downstream goes on finding it in `settings["api_key"]` as it always has.
    # One kept there that cannot be read now (the package was removed, the
    # keyring is locked) leaves the provider keyless, and its marker in place
    # so the key comes back with the keyring.
    for name, settings in data["providers"].items():
        if (isinstance(settings, dict) and settings.get("key_store") == "keyring"
                and not settings.get("api_key")):
            key = keystore.get(name, CONFIG_PATH)
            if key:
                settings["api_key"] = key
    _state = data
    return _state


def _for_the_file(state: dict) -> dict:
    """`state` as it is written: each key moved to the keyring where it can be.

    The keyring first, the file only when the keyring will not take it. A key
    that has just been put in the file - because the keyring is gone, or was
    switched off - loses its marker, so the next load reads the file and not a
    stale keyring entry.
    """
    written = json.loads(json.dumps(state))
    for name, settings in written.get("providers", {}).items():
        if not isinstance(settings, dict):
            continue
        key = settings.get("api_key")
        if key and keystore.put(name, CONFIG_PATH, key):
            settings.pop("api_key")
            settings["key_store"] = "keyring"
        elif key:
            settings.pop("key_store", None)
        live = state["providers"].get(name)
        if isinstance(live, dict):
            if settings.get("key_store"):
                live["key_store"] = settings["key_store"]
            else:
                live.pop("key_store", None)
    return written


_GONE = object()


def _merged(before: dict, ours: dict, theirs: dict) -> dict:
    """`theirs`, with what changed between `before` and `ours` put on top."""
    out = {}
    for key in {**theirs, **ours}:
        was, mine, now = (table.get(key, _GONE) for table in (before, ours, theirs))
        if isinstance(mine, dict) and isinstance(now, dict):
            value = _merged(was if isinstance(was, dict) else {}, mine, now)
        else:
            value = now if mine == was else mine
        if value is not _GONE:
            out[key] = value
    return out


def _take_over(merged: dict, ours: dict) -> None:
    """Bring what another session changed into the state in use, in place.

    Not for the provider in use: its model, address and key are what this
    session is talking to, and the three belong together."""
    live, active = load_state()["providers"], ours.get("active")
    ours = ours.get("providers") or {}
    for name, settings in (merged.get("providers") or {}).items():
        if name == active or not isinstance(settings, dict) or settings == ours.get(name):
            continue
        held = live.setdefault(name, {})
        key = settings.get("api_key") or (
            keystore.get(name, CONFIG_PATH) if settings.get("key_store") == "keyring" else "")
        held.clear()
        held.update(settings, **({"api_key": key} if key else {}))


def save_state() -> str:
    """Write the config, its keys in the keyring where there is one.

    Owner-only either way: a key the keyring would not take is in this file.
    Several sessions run at once and each read the file when it started, so
    only what this one changed is written over what is there now: written
    whole, a /model here took away a key just pasted in another terminal.
    """
    global _last_read, file_problem
    os.makedirs(CONFIG_DIR, mode=0o700, exist_ok=True)
    ours = _for_the_file(load_state())
    theirs = _read_file()
    merged = ours if theirs is None else _merged(_last_read, ours, theirs)
    # `private` keeps the key owner-only for the whole write. Creating the file
    # and chmodding it afterwards leaves a moment where the key is readable.
    kept = atomic.write_json(CONFIG_PATH, merged, private=True)
    file_problem = ""
    if kept:
        from aetheris.config import S
        print(f"  {S.WARN}⚠ {CONFIG_PATH} could not be read, so the keys in it are not in "
              f"use.{S.R} {S.MUTED}It is kept as {kept}{S.R}")
    _take_over(merged, ours)
    # What was not taken over is remembered as it is here, or the next save
    # would write it over the other session's choice as a change of this one's.
    active = ours.get("active")
    seen = {**(merged.get("providers") or {}), active: ours["providers"].get(active)}
    _last_read = json.loads(json.dumps({**merged, "active": active, "providers": {
        name: settings for name, settings in seen.items() if settings is not None}}))
    return CONFIG_PATH


def key_home() -> str:
    """Where a pasted key goes, in words - for the prompts that ask for one."""
    kept_in = keystore.backend_name()
    if kept_in:
        return kept_in
    why = keystore.trouble()
    return f"{CONFIG_PATH} (owner-only{f'; {why}' if why else ''})"


def has_saved_key(name: str) -> bool:
    settings = load_state()["providers"].get(name)
    return isinstance(settings, dict) and bool(settings.get("api_key")
                                               or settings.get("key_store"))


def key_variables() -> list:
    """Every environment variable a provider reads its key from."""
    return [variable for factory in PROVIDERS.values() for variable in factory.key_env]


def credentials() -> dict:
    """Every credential this harness holds, as {label: value}.

    For `vault.redact`, which keeps them out of anything a model is shown. The
    environment counts as much as the file: `env` prints a key from either.
    """
    found = {}
    for variable in key_variables():
        value = os.environ.get(variable, "").strip()
        if value:
            found.setdefault(value, f"${variable}")
    for name, settings in load_state()["providers"].items():
        if isinstance(settings, dict):
            value = str(settings.get("api_key") or "").strip()
            if value:
                found.setdefault(value, f"{name} key")
    return {label: value for value, label in found.items()}


def child_environment() -> dict:
    """`os.environ` without the provider keys - for what a model gets to run.

    A command the model runs inherits this process's environment, and `env`
    or `os.environ` would hand it every key set there. The output is redacted
    anyway; this is so there is nothing in it to redact, including in a form
    the redaction cannot recognise - base64, reversed, split across lines.
    A project that needs a key in its commands keeps it in `.env`, where the
    vault fills it in by name.
    """
    environment = dict(os.environ)
    for variable in key_variables():
        environment.pop(variable, None)
    return paths.command_environment(environment)


def split_model(spec: str) -> tuple:
    """("anthropic", "claude-haiku-5-5") for "anthropic:claude-haiku-5-5".

    ("", spec) for a model of the current provider - which is every spec whose
    part before the first colon is not a provider's name, so an Ollama tag like
    "qwen3:4b" stays one model name.
    """
    spec = (spec or "").strip()
    head, colon, rest = spec.partition(":")
    if colon and head.strip().lower() in PROVIDERS and rest.strip():
        return head.strip().lower(), rest.strip()
    return "", spec


def for_agent(spec: str) -> "Provider":
    """The provider a sub-agent runs on, for `spawn_agent`'s `model`.

    Its own instance, bound to the sub-agent's context with `BOUND`, so nothing
    the conversation uses moves: a sub-agent on another model, running beside
    others or in the background, used to swap the session's provider and model
    for as long as it ran. Another provider is built from a copy of its saved
    settings with the model put in, and checked with `ready()` before anything
    is sent - a missing key is a sentence for the hiring model, not a
    sub-agent that dies on its first request. A provider that runs its own
    agent loop (Attacca) cannot be one: there is no local loop to run.
    Raises ValueError with the reason.
    """
    name, model = split_model(spec)
    base = current()
    if not name or name == base.name:
        if not model or model == base.model:
            return base
        return type(base)({**base.settings, "model": model})
    factory = PROVIDERS[name]
    if factory.drives_turns:
        raise ValueError(f"{factory.label} runs its own agent loop, so a sub-agent "
                         f"cannot be run on it")
    provider = factory({**settings_for(name), "model": model})
    problem = provider.ready()
    if problem:
        raise ValueError(f"{factory.label} cannot run the sub-agent: {problem}")
    return provider


def _active_cache_clear() -> None:
    global _active
    _active = None


def settings_for(name: str) -> dict:
    return load_state()["providers"].setdefault(name, {})


def build(name: str) -> Provider | None:
    factory = PROVIDERS.get(name)
    return factory(settings_for(name)) if factory else None


def forget_key(name: str) -> tuple:
    """Delete a provider's saved API key. Returns (removed, detail).

    A key could be typed in and never taken back out: `_ensure_key` only asks
    when there is none, so a key pasted into the wrong provider, or one that
    has since been revoked, stayed in `providers.json` with nothing in the
    program able to remove it.

    Only the key goes. The model and base_url beside it are not secrets and
    are what makes reconnecting one step instead of three. An environment
    variable is not touched either - it is not ours to unset, and saying so is
    more use than quietly appearing to have done something.
    """
    if name not in PROVIDERS:
        return False, f"unknown provider '{name}' - try {', '.join(PROVIDERS)}"
    settings = settings_for(name)
    had_key = bool(settings.pop("api_key", None))
    if settings.pop("key_store", None):
        keystore.delete(name, CONFIG_PATH)
        had_key = True
    if not had_key:
        return False, ""
    save_state()
    # The live provider was built around the dict that just changed, but a
    # rebuild is what guarantees it rather than what happens to be true.
    _active_cache_clear()
    return True, CONFIG_PATH


def current() -> Provider:
    """The provider in use. Falls back to Ollama, which needs no account.

    A sub-agent's own provider (`for_agent`) when this context is one."""
    global _active
    bound = BOUND.get()
    if bound is not None:
        return bound
    if _active is None:
        _active = build(load_state().get("active", "ollama")) or OllamaProvider({})
    return _active


def connect(name: str, model: str = "", api_key: str = "",
            base_url: str = "") -> tuple:
    """Point the harness at a provider. Returns (provider, problem)."""
    global _active
    if name not in PROVIDERS:
        return None, f"unknown provider '{name}' - try {', '.join(PROVIDERS)}"

    settings = settings_for(name)
    if api_key:
        settings["api_key"] = api_key
    if base_url:
        settings["base_url"] = base_url
    if model:
        settings["model"] = model

    provider = build(name)
    load_state()["active"] = name
    _active = provider
    _sync_config(provider)
    save_state()
    return provider, provider.ready()


def chosen_window(name: str, model: str) -> int:
    """The window set for this model with `/context`, or 0."""
    chosen = settings_for(name).get("context")
    try:
        return int(chosen.get(model) or 0) if isinstance(chosen, dict) else 0
    except (TypeError, ValueError):
        return 0


def context_window(provider: Provider | None = None) -> tuple:
    """The window the conversation is fitted into, and where it came from.

    (tokens, "set") for one chosen with `/context`; (tokens, "model") for what
    a hosted model reports; (NUM_CTX, "NUM_CTX") otherwise. Models differ by
    an order of magnitude - one setting for all of them either wastes a
    hosted model's million or overruns a local one's memory.

    Ollama never takes the model's own figure: that is what the weights were
    trained to, not what the GPU has room for, and NUM_CTX is the number that
    was chosen for the GPU.
    """
    from aetheris import config
    provider = provider or current()
    chosen = chosen_window(provider.name, provider.model)
    if chosen:
        return chosen, "set"
    if provider.name != "ollama" and not provider.drives_turns and provider.model:
        reported = provider.window_limit()
        if reported:
            return reported, "model"
    return int(config.NUM_CTX), "NUM_CTX"


def set_window(tokens: int) -> str:
    """Set the window for the model in use; 0 goes back to the default."""
    provider = current()
    settings = settings_for(provider.name)
    chosen = settings.get("context") if isinstance(settings.get("context"), dict) else {}
    if tokens:
        chosen[provider.model] = int(tokens)
    else:
        chosen.pop(provider.model, None)
    if chosen:
        settings["context"] = chosen
    else:
        settings.pop("context", None)
    return save_state()


def set_effort(level: str) -> str:
    """Set the effort for the provider in use; "" goes back to the default."""
    settings = settings_for(current().name)
    if level:
        settings["effort"] = level
    else:
        settings.pop("effort", None)
    return save_state()


def _sync_config(provider: Provider) -> None:
    """Keep `config.MODEL` in step - the TUI and session files both read it."""
    try:
        from aetheris import config
        config.MODEL = provider.model or config.MODEL
    except Exception:
        pass


# ---------------------------------------------------------------------------
# trying again
# ---------------------------------------------------------------------------
#
# A rate limit, an overloaded server or a dropped connection says nothing about
# the request, and one of them used to end a turn - or the twelfth request of a
# deepthink chain, with the eleven before it thrown away. They are tried again,
# with a wait that doubles, but only before anything has arrived: a reply that
# has started streaming has been shown, and maybe paid for, and starting it over
# would print it twice.

RETRY_BASE_SECONDS = 1.0
RETRY_AFTER_CEILING = 60.0      # a server asking for longer is not waited on
_sleep = asyncio.sleep          # replaced by the tests


def retry_after(headers) -> float | None:
    """Seconds a `Retry-After` header asks for - a number or an HTTP date."""
    try:
        value = str(headers.get("retry-after") or headers.get("Retry-After") or "").strip()
    except AttributeError:
        return None
    if not value:
        return None
    try:
        return max(0.0, float(value))
    except ValueError:
        pass
    try:
        from email.utils import parsedate_to_datetime
        from datetime import datetime, timezone
        when = parsedate_to_datetime(value)
        if when.tzinfo is None:
            when = when.replace(tzinfo=timezone.utc)
        return max(0.0, (when - datetime.now(timezone.utc)).total_seconds())
    except (TypeError, ValueError, IndexError, OverflowError):
        return None


def _status_of(error: BaseException) -> int:
    status = getattr(error, "status", None) or getattr(error, "status_code", None)
    try:
        return int(status or 0)
    except (TypeError, ValueError):
        return 0


def _dropped_connection(error: BaseException) -> bool:
    """Whether the request never got an answer at all."""
    if isinstance(error, (ConnectionError, TimeoutError)):
        return True
    kinds = []
    try:
        import requests
        kinds += [requests.exceptions.ConnectionError, requests.exceptions.Timeout,
                  requests.exceptions.ChunkedEncodingError]
    except ImportError:
        pass
    try:
        import httpx                      # what the ollama client is built on
        kinds += [httpx.TransportError]
    except ImportError:
        pass
    return bool(kinds) and isinstance(error, tuple(kinds))


def retry_delay(error: BaseException, attempt: int) -> float | None:
    """How long to wait before try `attempt + 2`, or None to give up now."""
    from aetheris import config
    if attempt >= int(config.PROVIDER_RETRIES or 0):
        return None
    status = _status_of(error)
    if not (status == 429 or status >= 500 or (not status and _dropped_connection(error))):
        return None
    asked = getattr(error, "retry_after", None)
    if asked is not None:
        return float(asked) if asked <= RETRY_AFTER_CEILING else None
    return RETRY_BASE_SECONDS * (2 ** attempt)


async def stream_with_retry(open_stream, on_retry=None):
    """`open_stream()`'s chunks, opening it again while nothing has arrived.

    `on_retry(error, seconds, attempt)` is told before each wait, so the person
    watching a spinner knows why it is still spinning.
    """
    attempt = 0
    while True:
        started = False
        try:
            async for chunk in open_stream():
                started = True
                yield chunk
            return
        except Exception as error:
            if started:
                raise
            seconds = retry_delay(error, attempt)
            if seconds is None:
                raise
            attempt += 1
            if on_retry is not None:
                on_retry(error, seconds, attempt)
            await _sleep(seconds)


async def complete(messages: list, max_tokens: int) -> str:
    """One short non-streamed answer - used for session titles and summaries."""
    provider = current()
    if provider.drives_turns:
        # There is no model behind it to ask a side question of: everything
        # goes through the agent's session, which keeps its own context.
        raise RuntimeError(f"{provider.label} runs its own agent loop and cannot "
                           f"answer a one-off request like this one.")
    from aetheris import vault
    vault.hide_in(messages)
    pieces = []
    async for chunk in stream_with_retry(
            lambda: current().stream(messages, max_tokens=max_tokens)):
        if chunk.get("text"):
            pieces.append(chunk["text"])
    return "".join(pieces).strip()


def status_line() -> str:
    provider = current()
    problem = provider.ready()
    if problem:
        return f"{provider.label} ({problem})"
    where = f" · key {provider.key_source}" if provider.key_source else ""
    return f"{provider.label} · {provider.model}{where}"


def apply_startup() -> None:
    """Restore the last connection when the app starts.

    A key still in plaintext in `providers.json` moves into the keyring now
    that there is one, rather than waiting for the next /connect to do it.
    """
    state = load_state()
    if keystore.available() and any(
            isinstance(settings, dict) and settings.get("api_key")
            and settings.get("key_store") != "keyring"
            for settings in state["providers"].values()):
        try:
            save_state()
        except OSError:
            pass        # still in the file, still owner-only; tried again next start
    _sync_config(current())
