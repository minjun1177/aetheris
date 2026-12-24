"""Hire a second model for one self-contained job, and keep its mess out of here.

The assistant calls `spawn_agent` with a written brief. A fresh conversation is
started - its own system prompt, its own history, its own tool loop - it works
until it has an answer, and only that answer comes back as the tool result.

The point is not that two models are cleverer than one. It is that the twenty
file reads and dead-end greps a search takes are exactly the kind of thing that
fills a context window with material nobody needs again. A sub-agent spends its
own window on them and hands back a paragraph. It can also be pointed at a
different model, so a long mechanical search can run somewhere cheap while the
conversation stays on the good model.

What it may do:

* every tool the assistant has, minus the three in `DENIED` - it must not talk
  to the user directly, must not submit a plan, and by default must not hire
  anyone itself, because a recursive hiring chain is unbounded spend;
* nothing the assistant could not have done. Tool calls go through the same
  `dispatch_tool`, so the same permission rules apply and the same approval
  prompts appear. A sub-agent is not a way around a `deny` rule.

It is deliberately given a turn budget rather than the assistant's "shall I keep
going?" prompt: nobody wants to be asked about the inner workings of a job they
delegated precisely so they would not have to watch it.
"""

import asyncio
import contextvars
import itertools
import os
import threading
import time

from aetheris import config
from aetheris import images
from aetheris import providers
from aetheris import shell_session
from aetheris import sidebar
from aetheris import toolspec
from aetheris.config import S, _hr
from aetheris.systemprompt import tool_rules


# Not offered to a sub-agent, and refused if it asks anyway. The listing and the
# refusal read from this one tuple, so they cannot disagree.
DENIED = ("get_user_input", "submit_plan_for_approval", "spawn_agent")


def withheld(depth: int, allowed: list | None = None) -> tuple:
    """The tools this sub-agent does not get. One definition, three users:
    the listing it is given, the schemas it is sent, and the refusal it meets.

    `allowed` is a custom agent's tool list: everything else is withheld too.
    `DENIED` stays withheld whatever it lists.
    """
    denied = DENIED if depth >= config.SUBAGENT_MAX_DEPTH else DENIED[:2]
    if allowed is not None:
        denied = denied + tuple(t.name for t in toolspec.TOOLS
                                if t.name not in allowed and t.name not in denied)
    return tuple(denied)


def prompt(depth: int, native: bool | None = None, persona: str = "",
           allowed: list | None = None) -> str:
    """The sub-agent's system prompt: the same protocol, a different job.

    `persona` is a custom agent's own instructions, put in front."""
    from aetheris.systemprompt import native_tools_active
    if native is None:
        native = native_tools_active()
    catalogue = ("The tools you can use are supplied with this request. Use the "
                 "names and parameters exactly as they are given there."
                 if native else
                 "### AVAILABLE TOOLS:\n"
                 + toolspec.prompt_schema(exclude=withheld(depth, allowed)))
    return persona.strip() + ("\n\n" if persona.strip() else "") + f"""\
You are a sub-agent. Another AI is in the middle of a task for a user, hit a
piece of work that stands on its own, and hired you to do just that piece.

You are not talking to the user and never will. Everything you write goes back
to the AI that hired you, as the result of one tool call. So:

- Do the work with your tools. Do not ask for permission or clarification -
  there is nobody to answer, and a question wastes the whole call.
- If the brief is missing something, make the most reasonable assumption, carry
  on, and say in your report which assumption you made.
- When you are done, write your final report as plain text with NO tool call.
  That message is the entire answer the other AI receives, so it must stand on
  its own: what you found, where you found it, and what you could not settle.
  Quote the exact lines, paths and names that matter - the AI reading this
  cannot see any of the tool output you saw.
- Report what you actually found, including "the thing you asked about is not
  there". A confident wrong answer is worse than no answer, because the AI
  reading it has no way to check.

{catalogue}

{tool_rules(native)}
Write your report in the language the brief is written in.
"""


def models_prompt_section() -> str:
    """The models `spawn_agent` may be run on (`SUBAGENT_MODELS`), for the system prompt.

    "" when none are listed, so a prompt that never mentioned them is byte for
    byte what it was. In the list's own order: it is a cache prefix (5.10).
    """
    listed = [str(m).strip() for m in (config.SUBAGENT_MODELS or []) if str(m).strip()]
    if not listed:
        return ""
    rows = "\n".join(f"- {name}" for name in listed)
    return ("\n\n### SUB-AGENT MODELS\n"
            "spawn_agent's `model` may be any of these. Choose for the job: a "
            "small or local one for long mechanical work - searching, reading, "
            "listing - and a stronger one where the sub-agent has to judge or "
            "write code. Leave `model` out to use the one you are running on.\n"
            f"{rows}\n")


def brief(task: str, context: str = "") -> str:
    parts = [f"### YOUR TASK\n{task.strip()}"]
    if context.strip():
        parts.append(f"### WHAT THE HIRING AI ALREADY KNOWS\n{context.strip()}")
    parts.append("Begin. Use tools as needed, then write your final report.")
    return "\n\n".join(parts)


# ---------------------------------------------------------------------------
# the loop
# ---------------------------------------------------------------------------

# Set by whoever starts sub-agents it may have to stop - `llm_client` for the
# ones hired side by side - and read when one is started in this context.
CANCEL = contextvars.ContextVar("aetheris_subagent_cancel", default=None)


async def _work(task: str, context: str, depth: int, persona: str = "",
                allowed: list | None = None, cancel=None) -> str:
    # Imported here because `tools` imports this module to reach `run`, and at
    # module level that would close a circle.
    from aetheris.llm_client import (stream_reply, parse_tool_calls, strip_thinking,
                            native_tools, native_enabled, _from_native,
                            _render_call, NATIVE_ERROR, TOOL_CALL_TAG, _SMALLER)
    from aetheris.context import trim_to_fit
    from aetheris.tools import dispatch_tool
    from aetheris.tui import _fmt_tool_result

    messages = [{"role": "system",
                 "content": prompt(depth, native_enabled(), persona, allowed)},
                {"role": "user", "content": brief(task, context)}]
    budget = int(config.SUBAGENT_MAX_TURNS)
    last = ""
    nudged = False
    stop_blocks = 0

    use_native = native_enabled()
    denied = withheld(depth, allowed)
    schemas = native_tools(exclude=denied) if use_native else None
    if schemas is not None and allowed is not None:
        # MCP tools are not in `denied`; an agent gets only the ones it lists.
        schemas = [s for s in schemas if s["name"] in allowed]

    for turn in range(budget):
        if cancel is not None and cancel.is_set():
            return ((last.strip() + "\n\n") if last.strip() else "") + \
                "[The sub-agent was stopped before it finished.]"
        calls: list = []
        if turn:
            trim_to_fit(messages)
        reply = await stream_reply(messages, tools=schemas,
                                   calls_out=calls if use_native else None)
        last = reply if config.STORE_THINKING else strip_thinking(reply)
        cut = getattr(reply, "cut", "")
        parsed = _from_native(calls) if calls else parse_tool_calls(reply)

        if not parsed and (not last.strip() or (cut and TOOL_CALL_TAG in reply)):
            # Same trap as the assistant's own loop: a reasoning model can end a
            # turn having only thought. Losing a whole sub-agent to that is
            # expensive, so ask once before giving up on it.
            if not nudged:
                nudged = True
                messages.append({"role": "user", "content": (
                    (f"[System] Your last reply was cut off - {cut}. Nothing was run. {_SMALLER}. "
                     if cut else "[System] Your last reply was empty. ")
                    + "Reply now: either the "
                    "<tool_call> you decided on, or your final report.")})
                continue
            if cut:
                return f"[The sub-agent's reply was cut off twice - {cut}.]"
            return "[The sub-agent reasoned but never wrote a report.]"

        nudged = False
        if calls:
            last = ((last + "\n" if last.strip() else "")
                    + "\n".join(_render_call(c) for c in calls))
        messages.append({"role": "assistant", "content": last})

        if not parsed:
            from aetheris import hooks
            ended = hooks.run_event("SubagentStop", {"stop_hook_active": stop_blocks > 0})
            hooks.say(ended)
            if ended.block and stop_blocks < hooks.STOP_LIMIT:
                stop_blocks += 1
                messages.append({"role": "user", "content": f"[Hook] {ended.reason}"})
                continue
            return last.strip()

        for name, arguments in parsed:
            if cancel is not None and cancel.is_set():
                break               # the rest of this reply's calls are not made either
            if NATIVE_ERROR in arguments:
                result = (f"[Error] Your call to '{name}' could not be read: "
                          f"{arguments[NATIVE_ERROR]}. Nothing was run. Try again.")
            elif name in denied or (allowed is not None and name not in allowed):
                # `withheld(depth)`, not `DENIED`: that function exists so the
                # listing, the schemas and the refusal cannot disagree, and
                # this was the one of the three still reading the raw tuple.
                # With SUBAGENT_MAX_DEPTH raised above 1 - it is an ordinary
                # `/set` - a depth-1 sub-agent was handed `spawn_agent` in its
                # prompt and in its schemas and then refused it here, so it
                # spent its budget on a tool it had been told it had.
                result = (f"[System] '{name}' is not available to a sub-agent. "
                          "Finish the work you were given and write your report; "
                          "the AI that hired you will handle the rest.")
            else:
                result = dispatch_tool(name, arguments)
                if result is None:
                    result = (f"[Error] There is no tool named '{name}'. Use only "
                              "the tools listed in your system prompt.")
            # Outside the branch: a call that was refused or could not be read
            # is exactly the one the person watching needs to see, and showing
            # only the results that ran left a sub-agent looking idle while it
            # spent its budget knocking on a door it does not have.
            _fmt_tool_result(name, result)
            # Same arrangement the main loop uses: `view_image` leaves the path
            # behind and it is hung on the result message it belongs to. A
            # sub-agent sent to read a screenshot has to be able to see it.
            step = {"role": "user", "content": f"[Tool Result for '{name}']:\n{result}"}
            looked_at = images.take_pending()
            if looked_at:
                step["images"] = looked_at
            messages.append(step)

    # Out of turns. Ask for the report rather than throwing the work away - a
    # partial answer with its limits stated is still worth having.
    messages.append({"role": "user", "content": (
        f"[System] You have used all {budget} of your turns. Stop calling tools "
        "and write your final report now, from what you already have. Say plainly "
        "which parts you did not get to.")})
    reply = await stream_reply(messages)
    return strip_thinking(reply).strip() or last.strip() or "[No report.]"


def _in_own_context(depth: int, provider, cancel, persona: str, allowed,
                    task: str, context: str, background: bool = False):
    """The worker: a sub-agent's loop in a context of its own.

    Copied from the caller's, then given its depth and its provider, so two
    sub-agents - or one in the background and the conversation itself - each
    read their own (`config._PER_AGENT`, `providers.BOUND`). One in the
    background has nobody to ask and nothing on screen: its approvals are
    refusals, and only its report comes back.
    """
    outcome = {}

    def worker():
        shell_session.OWNER.set(cancel)
        CANCEL.set(cancel)          # for one it hires itself: stopped, both are
        config.SUBAGENT_DEPTH = depth
        config.POLICY_AUTO_ALLOW = False
        if background:
            config.SUBAGENT_QUIET = True
            config.UNATTENDED = True
        providers.BOUND.set(provider)
        try:
            outcome["value"] = asyncio.run(_work(task, context, depth, persona,
                                                 allowed, cancel))
        except BaseException as error:      # reported, never raised into the loop
            outcome["error"] = error

    return contextvars.copy_context(), worker, outcome


def _report(outcome: dict) -> str:
    if "error" in outcome:
        return f"[Error] The sub-agent stopped: {outcome['error']}"
    return outcome.get("value", "[Error] The sub-agent returned nothing.")


def _run_off_thread(task: str, context: str, depth: int, provider,
                    persona: str = "", allowed: list | None = None) -> str:
    """Run the sub-agent's loop on its own thread, and wait for it here.

    Tool handlers are ordinary blocking functions called from inside the
    assistant's event loop, so this one cannot simply `asyncio.run` - that loop
    is already running. A private thread gets a private loop, and blocking this
    thread until it finishes is what every other tool does anyway.
    """
    # One of several side by side has a flag already, shared with the others.
    cancel = CANCEL.get() or threading.Event()
    ctx, worker, outcome = _in_own_context(depth, provider, cancel, persona,
                                           allowed, task, context)
    thread = threading.Thread(target=ctx.run, args=(worker,), name="subagent", daemon=True)
    thread.start()
    try:
        # In steps: Windows does not let Ctrl+C into a wait without an end.
        while thread.is_alive():
            thread.join(0.2)
    except BaseException:       # given up on: it takes no other step, and stops this one
        cancel.set()
        shell_session.close_owned(cancel)
        from aetheris import tui
        tui.wait_for_question()
        raise
    return _report(outcome)


def _start_in_background(task: str, context: str, depth: int, provider, label: str,
                         persona: str = "", allowed: list | None = None) -> str:
    """`spawn_agent` with `background`: started, and handed back as a job id."""
    from aetheris import background
    job = background.AgentJob(f"sub-agent: {task.splitlines()[0][:60]}")
    try:
        background.adopt(job)
    except RuntimeError as full:
        return (f"[Error] Not started: {full}. Stop one with end_process, or run "
                "this sub-agent without background.")
    _banner("hired", label, task, "", note="in the background")
    ctx, work, outcome = _in_own_context(depth, provider, job.cancel, persona,
                                         allowed, task, context, background=True)
    working = {"model": label, "task": task.splitlines()[0], "since": time.monotonic()}

    def worker():
        sidebar.RUNNING.append(working)
        try:
            work()
        finally:
            sidebar.RUNNING.remove(working)
            job.finish(_report(outcome), failed="error" in outcome)

    threading.Thread(target=ctx.run, args=(worker,), name=f"subagent-{job.id}",
                     daemon=True).start()
    return (f"[Success] The sub-agent is working in the background as job {job.id}. "
            f"You will be told when it ends, with its report. Meanwhile read_background "
            f"with job '{job.id}' says whether it is done, and end_process with session "
            f"'{job.id}' stops it. It cannot ask the user anything, so a call that needs "
            f"approval is refused to it. Carry on with other work.")


ISOLATIONS = ("", "none", "worktree")
_hired = itertools.count(1)          # each sub-agent's id, for its hooks


def run(task: str, context: str = "", model: str = "", isolation: str = "",
        agent: str = "", background: bool = False) -> str:
    """The `spawn_agent` tool. Returns the sub-agent's report as the tool result.

    `isolation="worktree"` runs it in a git worktree of its own (`worktree.py`):
    the working directory is moved there for the length of the job - the
    assistant's own loop is blocked on this call, so nothing else is working in
    it meanwhile - and moved back however the job ends. `background` returns
    a job id at once instead (`_start_in_background`).
    """
    task = (task or "").strip()
    if not task:
        return ("[Error] spawn_agent needs a 'task'. Write the brief as if for "
                "someone who cannot see this conversation.")
    isolation = str(isolation or "").strip().lower()
    if isolation not in ISOLATIONS:
        return (f"[Error] isolation must be 'worktree' or left out, not '{isolation}'.")

    persona, allowed = "", None
    if str(agent or "").strip():
        from aetheris import agents
        defined = agents.discover()[0]
        chosen = defined.get(str(agent).strip())
        if chosen is None:
            return (f"[Error] There is no agent named '{agent}'. "
                    f"Available: {', '.join(defined) or 'none'}. Leave 'agent' out for a general one.")
        persona, allowed = chosen.body, chosen.tools
        if not model:
            model = agents.resolve_model(chosen.model)

    depth = int(config.SUBAGENT_DEPTH)
    limit = int(config.SUBAGENT_MAX_DEPTH)
    if depth >= limit:
        return (f"[System] Sub-agents may not hire sub-agents (depth limit {limit}). "
                "Do this part of the work yourself.")

    try:
        provider = providers.for_agent(model)
    except ValueError as refused:
        return (f"[Error] The sub-agent was not started: {refused}. "
                "Pick another model, or leave 'model' out to use this one.")
    label = model or provider.model

    if isolation == "worktree":
        # The working directory is the process's, and a worktree job moves it:
        # anything else working meanwhile would find itself in the worktree.
        from aetheris import background as jobs
        if background:
            return ("[Error] A sub-agent in its own worktree cannot run in the "
                    "background yet. Leave out one of the two.")
        busy = [j.id for j in jobs.running() if isinstance(j, jobs.AgentJob)]
        if busy:
            return (f"[Error] Not started: background sub-agent {', '.join(busy)} is "
                    "working in this directory, and a worktree job would move it. "
                    "Wait for it to end, or leave 'isolation' out.")

    # Claude Code's SubagentStart: it cannot stop the job, but what it says
    # goes into the brief, ahead of the first request.
    from aetheris import hooks
    started = hooks.run_event("SubagentStart", {"agent_id": f"agent-{next(_hired)}",
                                                "agent_type": str(agent or "").strip()
                                                or "general-purpose"})
    hooks.say(started)
    if started.context:
        context = "\n\n".join(part for part in (context.strip(),
                                                  f"[Hook context]\n{started.context}") if part)

    if background:
        return _start_in_background(task, context, depth + 1, provider, label,
                                    persona, allowed)

    tree = None
    if isolation == "worktree":
        from aetheris import worktree
        tree, problem = worktree.create()
        if tree is None:
            return (f"[Error] No worktree could be made for the sub-agent: {problem}. "
                    "Nothing was started. Leave 'isolation' out to run it here.")
        context = "\n\n".join(part for part in (worktree.note_for_brief(tree),
                                                   context.strip()) if part)

    _banner("hired", label, task, tree.path if tree else "")

    here = os.getcwd()
    left = ""
    try:
        if tree is not None:
            os.chdir(tree.path)
        working = {"model": label, "task": task.splitlines()[0], "since": time.monotonic()}
        sidebar.RUNNING.append(working)
        try:
            report = _run_off_thread(task, context, depth + 1, provider, persona, allowed)
        finally:
            sidebar.RUNNING.remove(working)
    finally:
        os.chdir(here)
        if tree is not None:
            # In the `finally`: a checkout left behind by a job that blew up is
            # a branch nobody knows to look at.
            from aetheris import worktree
            left = worktree.finish(tree)
    if left:
        report = f"{report.rstrip()}\n\n{left}"

    _banner("reported back", label, "")
    return report


def _banner(state: str, model: str, task: str, where: str = "", note: str = "") -> None:
    if config.SUBAGENT_QUIET:        # one of several: the hiring loop says it once
        return
    print(f"\n  {S.PURPLE}{'┌' if state == 'hired' else '└'}─ sub-agent {state}{S.R}"
          f"  {S.MUTED}{model}{f' · {note}' if note else ''}{S.R}")
    if where:
        print(f"  {S.PURPLE}│{S.R} {S.MUTED}in its own worktree: {where}{S.R}")
    if task:
        first = task.splitlines()[0]
        print(f"  {S.PURPLE}│{S.R} {S.GRAY}{first[:88]}{'…' if len(first) > 88 else ''}{S.R}")
    print(f"  {_hr(width=60)}")
