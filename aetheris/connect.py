"""`/connect` - point the harness at a model provider.

Interactive by default, because the useful part is picking a model from the
list the provider actually offers rather than typing an id from memory. It also
takes arguments for the times you already know what you want:

    /connect                      pick a provider, then a model
    /connect anthropic            pick a model from Anthropic
    /connect openai gpt-4o        connect straight to a model
    /connect status               what is connected, and what could be
    /connect forget anthropic     delete the API key saved for a provider
"""

import textwrap

from aetheris import config
from aetheris import providers
from aetheris.config import S, _hr, tw


def _print_problem(what: str, error) -> None:
    """A failure, in full, wrapped to the terminal rather than cut off.

    Providers answer a refused request with a sentence that names the reason
    and often the page that fixes it. Cutting that to fit one line removed the
    half worth reading, which is the half at the end.
    """
    print(f"  {S.ERR}✗ {what}:{S.R}")
    width = max(30, tw() - 6)
    for paragraph in str(error).splitlines() or [""]:
        for line in textwrap.wrap(paragraph.strip(), width) or [""]:
            print(f"  {S.MUTED}  {line}{S.R}")
    print()


class Cancelled(str):
    """What `_ask` returns for Ctrl+C: empty like a blank answer, and already
    said - so a caller that says "Cancelled." for a blank one can tell."""


def _ask(prompt: str, title: str = "", options=(), keyboard_only: bool = False) -> str:
    """One answer, from whoever is driving - unless it is a secret.

    `/model` typed on a phone used to put its numbered list on the phone and
    its "Select (0~20)" on a terminal nobody was sitting at, which is the hang
    the remote exists to prevent. So this goes through the same place every
    other blocking question does.

    `keyboard_only` is the exception, and it is for API keys only: a
    provider's, and an MCP server's at `/mcp login`. The remote is plain HTTP,
    so a key typed there crosses the network in the clear, and a provider key
    is not the person's to leak twice. Those are asked at the keyboard or not
    at all, and shown as `****` as they are typed.
    """
    from aetheris import remote
    from aetheris.tui import ask_the_driver
    if keyboard_only and remote.driven():
        print(f"  {S.WARN}⚠ An API key is only ever typed at the keyboard.{S.MUTED} "
              f"This link is plain HTTP; a key sent over it crosses the network "
              f"in the clear.{S.R}")
        print(f"  {S.MUTED}Set {S.GRAY}/connect{S.MUTED} again from the terminal, "
              f"or put the key in the environment.{S.R}\n")
        return ""
    try:
        answer = ask_the_driver(title or "Aetheris", (), options, prompt,
                                free_text=True, secret=keyboard_only)
    except KeyboardInterrupt:
        # Said, not just a blank line: every caller reads "" as giving up, and
        # without this the menu simply vanished as if the key had not worked.
        print(f"\n  {S.GRAY}Cancelled.{S.R}\n")
        return Cancelled("")
    return config.safe_text((answer or "").strip())


def _choose(title: str, rows: list, formatter) -> int:
    """Show a list and return the chosen index, or -1 - or -2 for Ctrl+C,
    which has already been said "Cancelled." for."""
    from aetheris import picker, remote, tools
    from aetheris.tui import hearing_ctrl_c
    if rows and tools._can_pick():
        # The arrows, not a number: a long model list scrolled its first rows
        # off the top of the screen, out of reach.
        try:
            with config.speaking(), hearing_ctrl_c():
                chosen = picker.browse(title, [remote._ANSI.sub("", formatter(row)) for row in rows],
                                       enter="chooses it")
            return -1 if chosen is None else chosen
        except KeyboardInterrupt:
            print(f"\n  {S.GRAY}Cancelled.{S.R}\n")
            return -2
        except RuntimeError:
            pass                # no list after all: the numbered one below
    print(f"\n  {S.BOLD}{S.ACCENT}{title}{S.R}")
    for i, row in enumerate(rows, 1):
        print(f"  {S.ACCENT}{i:3}.{S.R} {formatter(row)}")
    print(f"  {S.MUTED}  0.{S.R} {S.GRAY}Cancel{S.R}\n")
    # The same list the terminal just printed, as something to tap on: a phone
    # cannot see the numbered rows above and has no business guessing them.
    while True:
        raw = _ask(f"  {S.INFO}Select{S.R} {S.MUTED}(0~{len(rows)}){S.R} {S.INFO}›{S.R} ",
                   title=title,
                   options=[(str(i), formatter(row)) for i, row in enumerate(rows, 1)]
                           + [("0", "Cancel")])
        if isinstance(raw, Cancelled):
            return -2
        if not raw or raw == "0":
            return -1
        try:
            index = int(raw) - 1
        except ValueError:
            index = -1
        if 0 <= index < len(rows):
            return index
        # A slip of the finger is not a cancel: the whole /connect flow ended on it.
        print(f"  {S.ERR}Answer a number from 0 to {len(rows)}.{S.R}")


def _active_marker(problem: str) -> str:
    """The active provider's mark: connected only if it could answer now."""
    if problem:
        return f" {S.WARN}◀ selected, not usable{S.R}"
    return f" {S.OK}◀ connected{S.R}"


def show_status() -> None:
    print(f"\n  {S.BOLD}{S.ACCENT}Providers{S.R}")
    print(f"  {_hr(width=60)}")
    active = providers.current().name
    for name, factory in providers.PROVIDERS.items():
        provider = providers.build(name)
        problem = provider.ready()
        marker = _active_marker(problem) if name == active else ""
        state = f"{S.ERR}{problem}{S.R}" if problem else f"{S.OK}ready{S.R}"
        print(f"  {S.ACCENT}{provider.label}{S.R} {S.MUTED}({name}){S.R}  {state}{marker}")
        if provider.model:
            print(f"  {S.MUTED}│{S.R}  {S.GRAY}model{S.R}  {provider.model}")
        how = ("run here, called by the agent over Zyris" if provider.drives_turns
               else "native tool calling" if provider.supports_native_tools
               and config.NATIVE_TOOLS
               else "text <tool_call> protocol")
        print(f"  {S.MUTED}│{S.R}  {S.GRAY}tools{S.R}  {S.MUTED}{how}{S.R}")
        if provider.key_env:
            source = provider.key_source or f"{S.MUTED}not set{S.R}"
            print(f"  {S.MUTED}│{S.R}  {S.GRAY}key{S.R}    {source}"
                  f"   {S.MUTED}{provider.key_help}{S.R}")
        print(f"  {S.MUTED}╰─{S.R}")
    print(f"\n  {S.GRAY}Keys are read from the environment first, then "
          f"{S.MUTED}{providers.key_home()}{S.GRAY}.{S.R}")
    print(f"  {S.GRAY}Connect with {S.ACCENT}/connect <provider> [model]{S.GRAY}, "
          f"delete a saved key with {S.ACCENT}/connect forget <provider>{S.GRAY}.{S.R}\n")


def forget(name: str) -> None:
    """`/connect forget <provider>` - take a saved API key back out."""
    if not name:
        saved = [n for n in providers.PROVIDERS if providers.has_saved_key(n)]
        if not saved:
            print(f"  {S.GRAY}No API key is saved for any provider.{S.R}\n")
            return
        print(f"  {S.ERR}✗ Usage: /connect forget <provider>{S.R}")
        print(f"  {S.GRAY}Keys are saved for: {', '.join(saved)}{S.R}\n")
        return

    name = name.lower()
    removed, detail = providers.forget_key(name)
    if not removed:
        if detail:
            print(f"  {S.ERR}✗ {detail}{S.R}\n")
        else:
            print(f"  {S.GRAY}No API key was saved for {name}.{S.R}\n")
        return

    provider = providers.build(name)
    print(f"  {S.OK}✓ Deleted the API key saved for {provider.label}.{S.R} "
          f"{S.MUTED}({detail}){S.R}")
    if provider.key_source:
        # An environment variable still supplies one, and unsetting it is not
        # something this program can do for them. Better said than implied.
        print(f"  {S.WARN}⚠ {provider.label} still has a key from "
              f"{provider.key_source}{S.MUTED} - unset it in your shell to "
              f"remove that one.{S.R}")
    elif providers.current().name == name:
        print(f"  {S.WARN}⚠ That is the provider you are connected to, so it "
              f"cannot answer until you {S.ACCENT}/connect{S.WARN} again.{S.R}")
    print()


def _pick_provider() -> str:
    rows = [providers.build(name) for name in providers.PROVIDERS]
    active = providers.current().name

    def render(provider):
        problem = provider.ready(ask=False)     # what picking it will check for real
        mark = _active_marker(problem) if provider.name == active else ""
        note = f"{S.MUTED}{problem}{S.R}" if problem else f"{S.GRAY}{provider.model}{S.R}"
        return f"{S.WHITE}{provider.label}{S.R}  {note}{mark}"

    index = _choose("Connect to", rows, render)
    return rows[index].name if index >= 0 else Cancelled("") if index == -2 else ""


def _ensure_key(name: str) -> bool:
    """Ask for an API key if the provider needs one and has none."""
    provider = providers.build(name)
    if provider.pairs:
        # Checked before anything else: finding out the packages are missing
        # after walking to another device to type a code is the worse order.
        from aetheris import zyris
        try:
            zyris._libraries()
        except zyris.MissingDependency as error:
            print(f"  {S.ERR}✗ {error}{S.R}\n")
            return False
    if not provider.needs_key or provider.api_key:
        return True
    if provider.pairs:
        from aetheris import attacca
        return attacca.pair(provider)

    print(f"\n  {S.WARN}{provider.label} needs an API key.{S.R}")
    print(f"  {S.MUTED}{provider.key_help}{S.R}")
    print(f"  {S.MUTED}Set {' or '.join(provider.key_env)} in the environment to keep it "
          f"out of a file, or paste it here to save it to{S.R}")
    print(f"  {S.MUTED}{providers.key_home()}.{S.R}\n")
    key = _ask(f"  {S.INFO}API key{S.R} {S.MUTED}(blank to cancel){S.R} {S.INFO}›{S.R} ",
               title=f"{provider.label} API key", keyboard_only=True)
    if not key:
        if not isinstance(key, Cancelled):
            print(f"  {S.GRAY}Cancelled.{S.R}\n")
        return False
    providers.settings_for(name)["api_key"] = key
    return True


def _pick_model(name: str) -> str:
    provider = providers.build(name)
    print(f"  {S.MUTED}⟳ asking {provider.label} what it offers…{S.R}", end="", flush=True)
    try:
        models = provider.list_models()
    except Exception as error:
        # Wrapped, not cut. This is where a wrong API key is normally met, and
        # the sentence that says which key and how to fix it is longer than any
        # single line - truncating it left the one useful half off the end.
        print("\r\033[K", end="")
        if name == "ollama":
            # A daemon that is not running has no models to type in either;
            # its own sentence says where it was looked for.
            down = provider.ready()
            if down:
                print(f"  {S.ERR}✗ {down}{S.R} {S.GRAY}Start it - ollama serve - and "
                      f"/connect again.{S.R}")
                return ""
        _print_problem("Could not list models", error)
        return _ask(f"  {S.INFO}Model id{S.R} {S.MUTED}(blank to cancel){S.R} {S.INFO}›{S.R} ",
                    title=f"Which {provider.label} model?")
    print("\r\033[K", end="")

    if not models:
        return _ask(f"  {S.INFO}Model id{S.R} {S.MUTED}(blank to cancel){S.R} {S.INFO}›{S.R} ",
                    title=f"Which {provider.label} model?")

    def render(entry):
        detail = f"  {S.GRAY}{entry['detail']}{S.R}" if entry.get("detail") else ""
        return f"{S.WHITE}{entry['name']}{S.R}{detail}"

    index = _choose(f"{provider.label} models", models, render)
    return models[index]["name"] if index >= 0 else Cancelled("") if index == -2 else ""


def _size(count: int) -> str:
    if count >= 1024 ** 3:
        return f"{count / 1024 ** 3:.1f}GB"
    return f"{count / 1024 ** 2:.0f}MB"


def _offer_pull(provider, model: str) -> str:
    """Ask to download a model Ollama does not have, and do it. The problem left, or ""."""
    print(f"  {S.WARN}⚠ {model} is not pulled into Ollama yet.{S.R}")
    answer = _ask(f"  {S.INFO}Pull it now?{S.R} {S.MUTED}[Y/n]{S.R} {S.INFO}›{S.R} ",
                  title=f"Pull {model}?", options=[("y", "Pull it"), ("n", "Not now")])
    if isinstance(answer, Cancelled) or answer.lower() in ("n", "no"):
        return f"{model} is not pulled - run: ollama pull {model}"

    def show(status: str, completed: int, total: int) -> None:
        line = f"  {S.MUTED}⇣ {model}{S.R} {S.GRAY}{status}{S.R}"
        if total:
            line += (f" {S.WHITE}{completed * 100 // total:3d}%{S.R} "
                     f"{S.MUTED}{_size(completed)}/{_size(total)}{S.R}")
        print(f"\r\033[K{line}", end="", flush=True)

    try:
        problem = providers.ollama_pull(model, provider.host, show)
    except KeyboardInterrupt:
        print(f"\r\033[K  {S.GRAY}Pull stopped. What was downloaded is kept; "
              f"/connect again carries on from there.{S.R}")
        return f"{model} is not pulled - run: ollama pull {model}"
    print("\r\033[K", end="")
    if problem:
        return f"the pull failed: {problem}"
    print(f"  {S.OK}✓ Pulled {model}{S.R}")
    return provider.ready()


def run(argument: str) -> None:
    """Handle `/connect ...`. Everything it prints, it prints itself."""
    parts = argument.split()
    if parts and parts[0].lower() in ("status", "list", "-l"):
        show_status()
        return
    if parts and parts[0].lower() in ("forget", "logout"):
        forget(parts[1] if len(parts) > 1 else "")
        return

    name = parts[0].lower() if parts else ""
    name = {"google": "gemini"}.get(name, name)     # the list shows it as Google
    model = parts[1] if len(parts) > 1 else ""

    if name and name not in providers.PROVIDERS:
        print(f"  {S.ERR}✗ Unknown provider '{name}'. "
              f"Choose from: {', '.join(providers.PROVIDERS)}{S.R}\n")
        return

    if not name:
        name = _pick_provider()
        if not name:
            if not isinstance(name, Cancelled):
                print(f"  {S.GRAY}Cancelled.{S.R}\n")
            return

    if not _ensure_key(name):
        return

    if not model:
        model = _pick_model(name)
        if not model:
            if not isinstance(model, Cancelled):
                print(f"  {S.GRAY}Cancelled.{S.R}\n")
            return
    if model.startswith("/"):
        # A command typed into the model prompt, not a model: it used to be saved as one.
        print(f"  {S.ERR}✗ '{model}' is not a model id.{S.R} {S.GRAY}Nothing was "
              f"changed.{S.R}\n")
        return

    before = providers.current().name
    provider, problem = providers.connect(name, model=model)
    if problem and name == "ollama" and providers.ollama_needs_pull(model, provider.host):
        problem = _offer_pull(provider, model)
    if problem:
        # Chosen and saved, but not connected: "Connected" read as working.
        moved = "Switched to" if before != name else "Set"
        print(f"  {S.WARN}⚠ {moved} {provider.label} · {model}, but it is not ready: "
              f"{problem}.{S.R}\n")
        return
    where = f" {S.MUTED}(key {provider.key_source}){S.R}" if provider.key_source else ""
    print(f"  {S.OK}✓ Connected: {provider.label} · {provider.model}{S.R}{where}\n")
