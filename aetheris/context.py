import re
import sys
import asyncio
import itertools
from aetheris import config
from aetheris import providers
from aetheris.config import S
from aetheris.systemprompt import summarizeprompt


# How many characters go into one token, by script. Measured against the model
# actually running here: Korean prose came out at 2.2 characters per token,
# English prose at 4.7 and Python source at 3.2. One flat number cannot serve
# all three - the old 3.5 under-counted Korean by 1.6x, and under-counting is
# the dangerous direction, because it is how the context silently overflows.
#
# Latin sits below its prose measurement on purpose: a conversation full of
# code and tool output is denser than prose, and guessing low costs a little
# context while guessing high costs a truncated conversation.
_WIDE_CHARS_PER_TOKEN = 2.0     # Hangul, Kana, Han - one token per 2 characters
_LATIN_CHARS_PER_TOKEN = 4.0    # everything else, code included

# Every provider reports how many prompt tokens it actually charged for. That is
# ground truth for this model, this language and this kind of content, so it is
# folded back in and beats any table of constants - including a bundled
# tokenizer, which would be some *other* model's idea of a token.
_correction = None               # observed tokens / estimated tokens
_CORRECTION_WEIGHT = 0.3         # how fast it follows a change of subject


_WIDE = re.compile("[\u1100-\u11ff"      # Hangul Jamo
                   "\u2e80-\ua4cf"        # CJK radicals, Kana, Han
                   "\uac00-\ud7a3"        # Hangul syllables
                   "\uf900-\ufaff"        # CJK compatibility
                   "\uff00-\uff60]")      # fullwidth forms
# text -> its count. The sidebar recounts the whole conversation on every
# keystroke, and all but the newest message are texts it has counted before.
_wide_counts: dict = {}


def _wide_chars(text: str) -> int:
    """Characters from a script that packs roughly two per token."""
    count = _wide_counts.get(text)
    if count is None:
        if len(_wide_counts) > 2000:
            _wide_counts.clear()
        count = _wide_counts[text] = len(text) - len(_WIDE.sub("", text))
    return count


def _raw_estimate(messages: list[dict]) -> float:
    total = 0.0
    for message in messages:
        content = _text(message)
        wide = _wide_chars(content)
        total += wide / _WIDE_CHARS_PER_TOKEN
        total += (len(content) - wide) / _LATIN_CHARS_PER_TOKEN
    return total


def _estimate_tokens(messages: list[dict]) -> int:
    return int(_raw_estimate(messages) * (_correction or 1.0))


def observe_usage(messages: list[dict], prompt_tokens: int) -> None:
    """Learn from what the provider says it actually counted.

    `messages` must be exactly what was sent, before the reply was appended.
    Wildly off ratios are ignored: they mean the two do not describe the same
    request - a cached prompt, or a provider that counts images.
    """
    global _correction
    if prompt_tokens <= 0:
        return
    raw = _raw_estimate(messages)
    if raw < 50:                        # too short to measure anything from
        return
    ratio = prompt_tokens / raw
    if not 0.25 <= ratio <= 4.0:
        return
    _correction = (ratio if _correction is None
                   else _correction * (1 - _CORRECTION_WEIGHT)
                        + ratio * _CORRECTION_WEIGHT)


def _get_ctx_budget() -> int:
    """Tokens the conversation may grow to before it is compacted.

    85% of the window, less room for one reply. That room is capped at a
    quarter of the window: a whole `NUM_PREDICT` (6,144) out of a 12k window
    left about 4k for everything else - less than the system prompt alone -
    so the very first message was "compressed".
    """
    window, _source = providers.context_window()
    reserve = min(int(config.NUM_PREDICT), window // 4)
    return int(window * 0.85) - reserve


def window_needed(fixed: int) -> int:
    """The smallest power-of-two window that leaves real room after `fixed`."""
    want = (fixed * 2 + int(config.NUM_PREDICT)) / 0.85
    size = 8192
    while size < want:
        size *= 2
    return size


# Said once per session: the advice does not change between turns.
_too_small_warned = False


def _warn_window_too_small(fixed: int, budget: int) -> None:
    global _too_small_warned
    if _too_small_warned:
        return
    _too_small_warned = True
    window, _source = providers.context_window()
    print(f"\n  {S.WARN}⚠ The context window is too small for this harness:{S.R} "
          f"{S.MUTED}the system prompt and tools alone come to ~{fixed:,} tokens, "
          f"and a {window:,}-token window leaves {budget:,} before compacting. "
          f"Compressing the conversation cannot make room for that.{S.R}")
    print(f"  {S.GRAY}Raise it to {window_needed(fixed):,} or more: "
          f"{S.ACCENT}/context {window_needed(fixed)}{S.GRAY} for this model, "
          f"or {S.ACCENT}/set NUM_CTX {window_needed(fixed)}{S.GRAY} for every "
          f"local one.{S.R}\n")


def _get_summary_predict_tokens() -> int:
    # Sized off the local model's weights, which only Ollama reports; a hosted
    # model gets the middle setting.
    provider = providers.current()
    if provider.name != "ollama":
        return 400
    try:
        # Through the provider's host, not a bare `ollama.list()`: pointing the
        # harness at another machine used to move the chat and leave this
        # asking localhost what the model weighs.
        model_list = providers.ollama_client(getattr(provider, "host", "")).list()
        m_list = model_list.get("models", []) if isinstance(model_list, dict) else getattr(model_list, 'models', [])
        for m in m_list:
            name = m.get("model", m.get("name", "")) if isinstance(m, dict) else getattr(m, 'model', getattr(m, 'name', ''))
            if name == config.MODEL:
                size_gb = (m.get("size", 0) if isinstance(m, dict) else getattr(m, 'size', 0)) / (1024 ** 3)
                if size_gb >= 15.0: return 600
                if size_gb >= 7.0:  return 400
                return 250
    except Exception:
        pass
    return 300


# A tool result is trimmed from the middle, not from the end.
#
# Keeping only the front used to throw away the one line that mattered. The
# answer in a traceback is its **last** line - `RuntimeError: kaboom` - and the
# front is boilerplate: "Traceback (most recent call last):" and frames from
# inside the library. Head-only trimming kept the boilerplate and deleted the
# conclusion, and it did it permanently, because `manage_context` writes the
# trimmed list back over `messages`. On a local model, whose budget is small
# enough that this runs constantly, the harness was quietly removing the reason
# every failure failed and then wondering why the model could not fix it.
#
# The front still matters for the results that are not errors - the top of a
# file, the first search hits - so both ends are kept.
_TAIL_SHARE = 0.35

# Ceilings tried in order, loosest first, and only as far down as the budget
# forces. Trimming used to be unconditional at 3000 characters: with a 65536
# context and 49,000 tokens of headroom, asking to read a 12,000-character file
# returned a quarter of it and threw the rest away for good. The model then
# edited from a fragment - which is the failure the whole harness is built to
# avoid, arriving from inside the harness.
#
# 24000 stays as a backstop, because `read_file` has no ceiling of its own and a
# single result should not be able to eat the whole budget. The tighter steps
# only happen under real pressure, and compression follows if even 3000 is not
# enough.
_TRIM_STEPS = (24000, 12000, 6000, 3000)


def _text(message: dict) -> str:
    """A message's content as a string, whatever the message actually holds.

    `None` is the case that matters: a session file written with a null content,
    or a provider that reported a tool call and no text, puts one into the
    history - and every `startswith` below then raises on *every* later turn,
    because the bad message stays where it is. `_raw_estimate` has always
    defended against it; the rest of this module did not.
    """
    content = message.get("content")
    return content if isinstance(content, str) else ""


_CUT = re.compile(r"\n\.\.\.\[(\d+) chars omitted from the middle\]\.\.\.\n")


def _trim_tool_results(messages: list[dict], max_chars: int = 3000) -> list[dict]:
    result = []
    for m in messages:
        content = _text(m)
        if m.get("role") == "user" and content.startswith("[Tool Result") and len(content) > max_chars:
            tail_chars = int(max_chars * _TAIL_SHARE)
            head_chars = max_chars - tail_chars
            # One cut before says how much went then: that is still gone, and
            # the few characters saying so are no reason to cut it again.
            before = _CUT.search(content)
            left = len(content) - len(before[0]) if before else len(content)
            if left <= max_chars:
                result.append(m)
                continue
            omitted = left - max_chars + (int(before[1]) if before else 0)
            trimmed = (content[:head_chars]
                       + f"\n...[{omitted} chars omitted from the middle]...\n"
                       + content[-tail_chars:])
            result.append({**m, "content": trimmed})
        else:
            result.append(m)
    return result


def token_turns(history: list[dict] | None = None) -> list[dict]:
    """`config.token_history` folded into one entry per turn.

    The raw history has one entry per *request to the model*, and answering one
    thing the person asked for takes as many requests as it takes tools - plus
    six under deepthink, plus a whole sub-agent conversation. Reporting those
    separately said the person had asked five questions when they had asked one,
    and put the cost of a turn in five places.

    `requests` is kept because it is the part that was worth knowing: a turn
    that took nine requests is a turn worth looking at.

    An entry with no turn number comes from a session recorded before this
    existed. There is nothing to group it by, so it stands alone, exactly as it
    used to - and never merges with the entry beside it, which would invent a
    grouping the file does not support.
    """
    history = config.token_history if history is None else history
    turns: list[dict] = []
    previous = None
    for entry in history:
        turn = entry.get("turn")
        if turn is None or turn != previous or not turns:
            turns.append({"turn": turn, "prompt": 0, "completion": 0,
                          "cached": 0, "requests": 0})
        previous = turn
        turns[-1]["prompt"] += entry.get("prompt", 0) or 0
        turns[-1]["completion"] += entry.get("completion", 0) or 0
        turns[-1]["cached"] += entry.get("cached", 0) or 0
        turns[-1]["requests"] += 1
    return turns


def _get_conv_pairs(messages: list[dict]) -> list[list[dict]]:
    pairs: list[list[dict]] = []
    current: list[dict] = []
    for m in messages:
        if m.get("role") == "system":
            continue
        if m.get("role") == "user" and not _text(m).startswith("[Tool Result"):
            if current:
                pairs.append(current)
            current = [m]
        else:
            current.append(m)
    if current:
        pairs.append(current)
    return pairs


_SUMMARY_BLOCK = re.compile(r'\n\n<SUMMARY>\n?(.*?)\n?</SUMMARY>', re.DOTALL)


async def _compress_context(messages: list[dict], focus: str = "",
                            trigger: str = "auto") -> bool:
    conv_msgs = [m for m in messages if m.get("role") != "system"]
    if not conv_msgs:
        return False

    from aetheris import hooks
    hooks.say(hooks.run_event("PreCompact", {"trigger": trigger}))
    predict_tokens = _get_summary_predict_tokens()
    prompt = summarizeprompt()
    if focus:
        # `/compact <focus>`: the person knows what the rest of the session is
        # for, which no summariser can guess.
        prompt += (f"Above all, keep everything needed for this, in full: {focus}\n"
                   "Anything unrelated to it can be one line or left out.\n\n")
    # The summary already in the system prompt is part of the history being
    # summarised. Left out, a second compression replaced it with a summary of
    # only what came after it, and the start of the session was gone.
    earlier = _SUMMARY_BLOCK.search(_text(messages[0])) if messages else None
    if earlier and earlier.group(1).strip():
        prompt += f"[Summary of the conversation before this]: {earlier.group(1).strip()}\n\n"
    for m in conv_msgs:
        role = "User" if m.get("role") == "user" else "Assistant"
        content = re.sub(r'<tool_call>.*?</tool_call>', '', _text(m), flags=re.DOTALL).strip()
        if content:
            if m.get("role") == "user" and _text(m).startswith("[Tool Result"):
                content = content[:400] + ("..." if len(content) > 400 else "")
            prompt += f"[{role}]: {content}\n\n"

    summary_msg = [{"role": "user", "content": prompt}]

    async def spinner():
        frames = [
            f"{S.PURPLE}    ·  {S.R}",
            f"{S.PURPLE}   · · {S.R}",
            f"{S.PURPLE}  · · ·{S.R}",
            f"{S.PURPLE} · · · {S.R}",
            f"{S.PURPLE}· · ·  {S.R}",
            f"{S.PURPLE} · ·   {S.R}",
        ]
        cycle = itertools.cycle(frames)
        try:
            while True:
                frame = next(cycle)
                sys.stdout.write(f'\r  {frame} {S.GRAY}Compressing context…{S.R}  ')
                sys.stdout.flush()
                await asyncio.sleep(0.15)
        except asyncio.CancelledError:
            sys.stdout.write('\r\033[K')
            sys.stdout.flush()

    spin_task = asyncio.create_task(spinner())
    try:
        summary = await providers.complete(summary_msg, max_tokens=predict_tokens)
    except Exception:
        summary = ""
    finally:
        if not spin_task.done():
            spin_task.cancel()
            try: await spin_task
            except asyncio.CancelledError: pass

    if not summary or summary.startswith("(Summary failed"):
        return False

    sys_content = messages[0]["content"]
    sys_content = re.sub(r'\n\n<SUMMARY>.*?</SUMMARY>', '', sys_content, flags=re.DOTALL).strip()
    new_sys = f"{sys_content}\n\n<SUMMARY>\n{summary}\n</SUMMARY>"
    messages[0]["content"] = new_sys
    # What a SessionStart hook has to say after compaction; it reaches the
    # prompt the next time that is rebuilt.
    hooks.say(hooks.session_start("compact"))
    return True


async def compact(messages: list[dict], focus: str = "", keep: int = 1) -> dict | None:
    """`/compact`: summarise the conversation now, keeping the last `keep` exchanges.

    The automatic path waits until the window is nearly full and keeps two
    exchanges. Asked for by hand, it happens when the person decides - before a
    new part of the job, after a long dead end - and with what to keep in mind.
    Changes `messages` in place. Returns the before/after estimate, or None
    when there was nothing to summarise or the summary failed.
    """
    pairs = _get_conv_pairs(messages)
    if not pairs:
        return None
    # At least one exchange is summarised, or there was nothing to compact.
    keep = max(0, min(keep, len(pairs) - 1))
    before = _estimate_tokens(messages)
    if not await _compress_context(messages, focus=focus, trigger="manual"):
        return None
    kept = pairs[-keep:] if keep > 0 else []
    messages[:] = [messages[0]] + [msg for pair in kept for msg in pair]
    _sync_loaded_skills(messages)
    _sync_loaded_mcp_servers(messages)
    return {"before": before, "after": _estimate_tokens(messages),
            "pairs": len(pairs), "kept": len(kept)}


def _sync_loaded_skills(messages: list[dict]) -> None:
    """Forget skills whose instructions were pruned out of the context.

    Without this the model is told a skill is "already loaded" long after the
    compressor dropped the message that carried its instructions.
    """
    if not config.LOADED_SKILLS:
        return
    blob = "\n".join(_text(m) for m in messages)
    config.LOADED_SKILLS[:] = [n for n in config.LOADED_SKILLS if f"[Skill: {n}]\nSource:" in blob]


def _sync_loaded_mcp_servers(messages: list[dict]) -> None:
    """Forget an MCP server whose tool listing was pruned out of the context.

    Same trap as the skills above, one layer along: the model is told a
    server's tools are "already loaded" after the compressor dropped the
    message that listed them, and then guesses their parameters.
    """
    if not config.LOADED_MCP_SERVERS:
        return
    from aetheris import mcp_client
    config.LOADED_MCP_SERVERS[:] = mcp_client.loaded_in(messages)


def trim_to_fit(messages: list[dict]) -> bool:
    """Cut tool results until a turn still going on fits the window. True when it does.

    What the last reply asked for is what the model is about to read, so it is
    the last to give way; results read earlier in the turn go first.
    """
    budget = _get_ctx_budget()
    if _estimate_tokens(messages) <= budget:
        return True
    newest = _newest_reply(messages)
    earlier, latest = messages[:newest], messages[newest:]
    tries = [(ceiling, None) for ceiling in (*_TRIM_STEPS, 1000)]
    tries += [(1000, ceiling) for ceiling in _TRIM_STEPS]
    for older, last in tries:
        cut = _trim_tool_results(earlier, older) + (
            latest if last is None else _trim_tool_results(latest, last))
        if _estimate_tokens(cut) <= budget:
            break
    messages[:] = cut
    return _estimate_tokens(cut) <= budget


def _newest_reply(messages: list[dict]) -> int:
    """Where the model's last reply is: it and what it brought back follow."""
    return next((at for at in range(len(messages) - 1, 0, -1)
                 if messages[at].get("role") == "assistant"), len(messages))


# How the harness begins what it says itself in the person's role.
_HARNESS_SAYS = re.compile(r"\[(Tool Result|System|Hook|Deepthink|Background|Shell|Channel)\b|<new-diagnostics")


def _typed(message: dict) -> bool:
    """Whether a message is the person's own, not a result or a note of the harness."""
    return message.get("role") == "user" and not _HARNESS_SAYS.match(_text(message))


def _asked_for(messages: list[dict], began: int, newest: int) -> list[dict]:
    """What a turn is about: the message it began with, the person's request when
    that is a note (a Stop hook's, a stage of deepthink), and what they said since."""
    first = began - 1
    if all(m.get("role") == "user" and not _text(m).startswith("[Tool Result") for m in messages[1:began]):
        first = 1                       # what was kept here the last time
    while first > 1 and not any(_typed(m) for m in messages[first:began]):
        first -= 1
    return [m for at, m in enumerate(messages[first:newest], first) if at == began - 1 or _typed(m)]


async def fit_turn(messages: list[dict], began: int) -> int:
    """Keep a turn inside the window between its own requests; where it begins now.

    `manage_context` runs once, before a turn. One that reads file after file
    outgrew the window by itself, and a local server then drops the oldest
    messages to make it fit - the request being worked on among the first.
    """
    if trim_to_fit(messages):
        return began
    newest = _newest_reply(messages)
    if newest <= began:
        return began                    # nothing between the request and its last step
    asked = _asked_for(messages, began, newest)
    bare = {**messages[0], "content": _SUMMARY_BLOCK.sub("", _text(messages[0]))}
    if (_estimate_tokens([bare, *asked, *messages[newest:]]) + _get_summary_predict_tokens()
            > _get_ctx_budget()):
        return began                    # too much with nothing else in it: a summary makes no room
    print(f"\n  {S.WARN}⚠ Context limit approaching. Compressing…{S.R}")
    # Shares the system message, which is where the summary goes.
    if not await _compress_context(messages[:newest]):
        return began
    messages[:] = [messages[0], *asked, *messages[newest:]]
    trim_to_fit(messages)
    _sync_loaded_skills(messages)
    _sync_loaded_mcp_servers(messages)
    print(f"  {S.OK}✓ Context compressed.{S.R}\n")
    return 1 + len(asked)


async def manage_context(messages: list[dict]) -> None:
    await _manage_context(messages)
    _sync_loaded_skills(messages)
    _sync_loaded_mcp_servers(messages)


async def _manage_context(messages: list[dict]) -> None:
    budget = _get_ctx_budget()

    # Each candidate is built from the untrimmed list, so a result is never
    # trimmed twice and the omission counts stay true.
    tightest = list(messages)
    for ceiling in _TRIM_STEPS:
        tightest = _trim_tool_results(messages, ceiling)
        if _estimate_tokens(tightest) <= budget:
            if tightest != messages:
                messages[:] = tightest
            return

    # None of the ceilings was enough, so the tightest one stands and the rest
    # of this function goes on to compress. Named rather than left as the loop
    # variable: an empty `_TRIM_STEPS` would otherwise be a NameError here.
    messages[:] = tightest

    # When the part that is never compressed - the system prompt, which carries
    # the tools over the text protocol - already fills the budget, summarising
    # the conversation buys nothing and costs a request every turn. Say what
    # would help instead.
    fixed = _estimate_tokens(messages[:1])
    if fixed >= budget:
        _warn_window_too_small(fixed, budget)
        return

    pairs = _get_conv_pairs(messages)
    n_pairs = len(pairs)

    if n_pairs <= 2:
        if _estimate_tokens(messages) > budget:
            print(f"\n  {S.WARN}⚠ Context limit approaching. Compressing…{S.R}")
            ok = await _compress_context(messages)
            if ok:
                latest = pairs[-1] if pairs else []
                messages[:] = [messages[0]] + latest
                print(f"  {S.OK}✓ Context compressed.{S.R}\n")
        return

    print(f"\n  {S.WARN}⚠ Context limit approaching. Compressing…{S.R}")
    ok = await _compress_context(messages)
    if ok:
        keep = pairs[-2:]
        keep_msgs = [msg for pair in keep for msg in pair]
        messages[:] = [messages[0]] + keep_msgs
        print(f"  {S.OK}✓ Context compressed ({n_pairs} → {len(keep)} pairs kept).{S.R}\n")
        return

    print(f"  {S.WARN}⚠ Summary failed. Dropping oldest turns…{S.R}")
    while _estimate_tokens(messages) > budget and len(_get_conv_pairs(messages)) > 2:
        cur_pairs = _get_conv_pairs(messages)
        keep_pairs = cur_pairs[1:]
        keep_msgs = [msg for pair in keep_pairs for msg in pair]
        messages[:] = [messages[0]] + keep_msgs

    dropped = n_pairs - len(_get_conv_pairs(messages))
    if dropped > 0:
        print(f"  {S.OK}✓ Dropped {dropped} oldest turn(s).{S.R}\n")
