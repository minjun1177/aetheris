"""`.env` values the model is never told, and the harness pastes in itself.

A `.env` is the one file whose contents *are* the secret, and a value the model
reads does not stay read: it goes to the provider, and it is written into
`~/.aetheris/sessions/*.json` and stays there. One `read_file` and a key is in
two places nobody would think to check.

So the model is shown `STRIPE_KEY={{env:STRIPE_KEY}}` and, when it writes that
placeholder into something that *runs*, the harness puts the real value in on
the way to the tool. The checks below are the ones that decide whether that is
a feature or a leak with extra steps:

* the value never reaches the model, by any of the four routes it could take;
* the placeholder does reach the shell as the real key, so the model can use a
  secret it has never seen;
* and it is never written *into* a file, in either direction - not expanded on
  the way in, and not allowed to overwrite the value it names.

The last one is the one worth staring at. `{{env:X}}` expanded into a file body
would be a copy-out: write it, read it back, and the model has the key. The
same placeholder written over `.env` would be a copy-*away*: the key replaced
by its own name, by a model that cannot see either and would never know.
"""
import contextlib
import io
import json
import os
import shutil
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
HOME = tempfile.mkdtemp(prefix="vault-home-")
os.environ["AETHERIS_HOME"] = HOME

from aetheris import config          # noqa: E402
from aetheris import tools           # noqa: E402
from aetheris import vault           # noqa: E402

failures = []


def check(label, ok, extra=""):
    if not ok:
        failures.append(label)
    print(f"  [{'ok  ' if ok else 'FAIL'}] {label}{f'  {extra}' if extra else ''}")


def quietly(function, *arguments):
    """Run a tool without its approval box and progress lines on screen."""
    with contextlib.redirect_stdout(io.StringIO()):
        return function(*arguments)


KEY = "sk_live_51H8xQzAbCdEfGhIjKlMnOp"
URL = "postgres://admin:hunter2xyz@db.internal:5432/app"

origin = os.getcwd()
WORK = tempfile.mkdtemp(prefix="vault-work-")
os.chdir(WORK)

config.AUTO_ALLOW = True                # no terminal here to approve anything
config.PERMISSIONS_ENABLED = False
config.GIT_AUTO_COMMIT = False
config.CHANNEL_ENABLED = False
config.AUTO_VERIFY = False

try:
    with open(".env", "w", encoding="utf-8") as handle:
        handle.write("# the real thing\n"
                     f"STRIPE_KEY={KEY}\n"
                     f'DATABASE_URL="{URL}"\n'
                     "APP_ENV=development\n"      # a word, not a secret
                     "PORT=8080\n"                # a number, not a secret
                     "SHORT=abc\n")               # too short to hide safely
    vault._cache.clear()

    # ----------------------------------------------------------------------
    print("--- what counts as a secret ---")
    known = vault.known()
    check("a long opaque value does", known.get("STRIPE_KEY") == KEY)
    check("so does a URL with a password in it", known.get("DATABASE_URL") == URL)
    check("a plain word does not", "APP_ENV" not in known, str(sorted(known)))
    check("nor does a number", "PORT" not in known)
    # The dangerous one: hiding `abc` would rewrite every "abc" in every result.
    check("nor does anything too short to hide safely", "SHORT" not in known)
    check("comments are not settings", len(known) == 2, str(sorted(known)))

    # ----------------------------------------------------------------------
    print("\n--- the value does not reach the model ---")
    read = quietly(tools.dispatch_tool, "read_file", {"filepath": ".env"})
    check("read_file gives the name, not the value",
          KEY not in read and "{{env:STRIPE_KEY}}" in read, read[:70])
    check("and the same for every secret in the file",
          URL not in read and "{{env:DATABASE_URL}}" in read)
    check("what is not a secret is left exactly as it is",
          "APP_ENV=development" in read and "PORT=8080" in read)

    # The shell on the other side of `run_cmd` is `cmd.exe` on Windows, which
    # has none of `cat`, `grep` or `test`. Spelled the Unix way these checks do
    # not fail there - they pass on the error message, which proves nothing.
    # A CI runner hides that too: Git for Windows leaves the lot on PATH.
    WINDOWS = os.name == "nt"

    printed = quietly(tools.dispatch_tool, "run_cmd",
                      {"command": "type .env" if WINDOWS else "cat .env"})
    check("a command that prints it is redacted too", KEY not in printed, printed[:60])

    listed = quietly(tools.dispatch_tool, "run_cmd",
                     {"command": "findstr sk_live_ .env" if WINDOWS
                      else "grep -o 'sk_live_[A-Za-z0-9]*' .env"})
    check("and so is a command that goes looking for it", KEY not in listed)

    # `@.env` reaches read_file directly rather than through dispatch_tool.
    from aetheris import mentions          # noqa: E402
    attached, notes, _pictures = mentions.expand("what is in @.env")
    check("an @ attachment is redacted as well", KEY not in attached, str(notes))

    # ----------------------------------------------------------------------
    print("\n--- and the harness pastes it in where it runs ---")
    # Proof the *real* key reached the shell, without printing it: the command
    # only succeeds if the value is there to be matched. A command using a
    # secret runs under a SECRET_RULES rule (test_secrets.py has the policy).
    proof = {"command": 'if "{{env:STRIPE_KEY}}"=="' + KEY + '" '
                        'echo THE-REAL-VALUE-ARRIVED' if WINDOWS
             else 'test "{{env:STRIPE_KEY}}" = "' + KEY + '" '
                  '&& echo THE-REAL-VALUE-ARRIVED'}
    config.SECRET_RULES = [tools._exact_secret_rule("run_cmd", proof)]
    ran = quietly(tools.dispatch_tool, "run_cmd", proof)
    check("a placeholder reaches the shell as the value",
          "THE-REAL-VALUE-ARRIVED" in ran, ran[:60])
    check("and the result still comes back redacted", KEY not in ran)

    check("the tool is handed the value", vault.fill_in(
        "run_cmd", {"command": "curl {{env:STRIPE_KEY}}"})["command"].endswith(KEY))
    check("but the call the conversation keeps is not changed",
          "{{env:" in vault.fill_in("write_file",
                                    {"content": "{{env:STRIPE_KEY}}"})["content"])
    check("a tool that is not on the list gets the placeholder",
          vault.fill_in("mcp__x__y", {"command": "{{env:STRIPE_KEY}}"})["command"]
          == "{{env:STRIPE_KEY}}")
    check("an unknown name is left alone rather than emptied",
          vault.restore("{{env:NOT_A_KEY}}") == "{{env:NOT_A_KEY}}")

    # ----------------------------------------------------------------------
    print("\n--- a file is never how it gets out, or lost ---")
    written = quietly(tools.dispatch_tool, "write_file",
                      {"filepath": "copy.txt", "content": "{{env:STRIPE_KEY}}"})
    check("a placeholder written to a file stays a placeholder",
          written.startswith("[Success]")
          and open("copy.txt", encoding="utf-8").read().strip() == "{{env:STRIPE_KEY}}")
    check("so reading it back gives the model nothing new",
          KEY not in quietly(tools.dispatch_tool, "read_file", {"filepath": "copy.txt"}))

    refused = quietly(tools.dispatch_tool, "write_file",
                      {"filepath": ".env", "content": "STRIPE_KEY={{env:STRIPE_KEY}}\n"})
    check("writing the placeholder over the real value is refused",
          refused.startswith(config.TOOL_ERROR_PREFIX), refused[:70])
    check("and it says which secret it was protecting", "STRIPE_KEY" in refused)
    check("the file is untouched", KEY in open(".env", encoding="utf-8").read())

    example = quietly(tools.dispatch_tool, "write_file",
                      {"filepath": ".env.example", "content": "STRIPE_KEY={{env:STRIPE_KEY}}\n"})
    check("but a file that holds no secret takes one happily",
          example.startswith("[Success]"), example[:60])
    check("an example file is not read as a source of secrets",
          all(not p.endswith(".example") for p in vault.files()), str(vault.files()))

    # ----------------------------------------------------------------------
    print("\n--- editing a line the model only saw redacted ---")
    # Quoting back exactly what it was shown must be understood. Otherwise the
    # model is told "line 1 is not what you say it is", shown the same redacted
    # line again, and has nowhere left to go.
    with open("app.conf", "w", encoding="utf-8") as handle:
        handle.write(f"token = {KEY}\nname = app\n")
    rows = quietly(tools.dispatch_tool, "read_file", {"filepath": "app.conf"})
    first = rows.splitlines()[0]
    check("the row it is given names the secret", "{{env:STRIPE_KEY}}" in first, first)
    edited = quietly(tools.dispatch_tool, "edit_file",
                     {"filepath": "app.conf", "old_content": first,
                      "new_content": "token = read-from-env"})
    check("quoting that row back is understood",
          edited.startswith("[Success]"), edited.splitlines()[0][:80])
    check("and the edit landed",
          "token = read-from-env" in open("app.conf", encoding="utf-8").read())

    # ----------------------------------------------------------------------
    print("\n--- what the model is told, and the way out ---")
    section = vault.prompt_section()
    check("the prompt names the secrets it has", "STRIPE_KEY" in section)
    check("and never their values", KEY not in section and URL not in section)
    check("it says the file is not broken", "not a broken file" in section)

    config.SECRET_REDACT = False
    try:
        vault._cache.clear()
        check("turning it off gives the old behaviour back",
              vault.redact(f"key={KEY}") == f"key={KEY}")
        check("and says nothing in the prompt", vault.prompt_section() == "")
    finally:
        config.SECRET_REDACT = True
        vault._cache.clear()

    # A project with no .env is the ordinary case and must cost nothing.
    os.remove(".env")
    vault._cache.clear()
    check("with no .env there is nothing to hide", vault.known() == {})
    check("and text is handed back unchanged",
          vault.redact("nothing to do here") == "nothing to do here")

    # The person's shell holds credentials of its own - GH_TOKEN, AWS keys -
    # and `env` used to print every one of them into the conversation.
    os.environ["GH_TOKEN"] = "ghp_testtoken1234567890abcdef"
    os.environ["SSH_AUTH_SOCK"] = "/tmp/ssh-agent-socket-path"
    os.environ["MY_SERVICE_PASSWORD"] = "hunter2hunter2"
    try:
        # Only these three: a CI runner's whole environment is longer than a
        # tool result keeps, and a line cut off proves nothing either way.
        printed = quietly(tools.dispatch_tool, "run_cmd", {"command":
                          "set GH_TOKEN & set SSH_AUTH_SOCK & set MY_SERVICE_PASSWORD"
                          if WINDOWS else
                          "env | grep -E '^(GH_TOKEN|SSH_AUTH_SOCK|MY_SERVICE_PASSWORD)='"})
        check("a credential in the environment is not printed to the model",
              "ghp_testtoken1234567890abcdef" not in printed
              and "hunter2hunter2" not in printed, printed[:80])
        check("it is named as the variable instead", "[hidden: $GH_TOKEN]" in printed)
        check("a name that only looks like one is left alone",
              "/tmp/ssh-agent-socket-path" in printed)
        used = quietly(tools.dispatch_tool, "run_cmd",
                       {"command": "echo %GH_TOKEN:~0,4%" if WINDOWS else 'echo "$GH_TOKEN" | cut -c1-4'})
        check("and the command itself still has it", "ghp_" in used, used[:60])
    finally:
        for name in ("GH_TOKEN", "SSH_AUTH_SOCK", "MY_SERVICE_PASSWORD"):
            os.environ.pop(name, None)

    print("\n--- nothing reaches a model with a secret in it, whatever put it in the conversation ---")
    import asyncio
    import types
    from aetheris import attacca, llm_client, providers, systemprompt, verify

    class Scripted(providers.Provider):
        """Answers "ok", and keeps what it was sent."""
        name, label, needs_key = "scripted", "Scripted", False
        sent = []

        def ready(self, ask=True):
            return ""

        async def stream(self, messages, max_tokens=None, tools=None):
            Scripted.sent.append(json.dumps(messages, ensure_ascii=False))
            yield {"text": "ok"}
            yield {"done": True}

    room = tempfile.mkdtemp(prefix="vault-exit-")
    os.chdir(room)
    vault.forget_walk()
    with open(".env", "w", encoding="utf-8") as handle:
        handle.write(f"PAYMENT_KEY={KEY}\n")
    with open("AGENTS.md", "w", encoding="utf-8") as handle:
        handle.write("Settings are in @.env\n")
    was_active, was_context = providers._active, config.CHANNEL_ENABLED
    providers._active, config.CHANNEL_ENABLED = Scripted({"model": "m"}), False
    real = verify.pending, verify.run_pending
    reports = [verify.Report(False, "pytest", "python -m pytest", room, ["a.py"],
                             f"key = '{KEY}'\nE  assert 2 == 3", 0.1, "")]
    verify.pending = lambda: bool(reports)
    verify.run_pending = lambda: [reports.pop()]
    try:
        system = "You are a harness." + systemprompt.load_context_file()
        check("(the instructions file did bring the .env in)", KEY in system)
        talk = [{"role": "system", "content": system}, {"role": "user", "content": "hi"}]
        quietly(asyncio.run, llm_client.side_question(list(map(dict, talk)), "and this?"))
        check("not in a side question", KEY not in Scripted.sent[-1])
        # A tool call, so that the turn goes on and a failed check is added to it.
        Scripted.stream, plain = (lambda self, messages, max_tokens=None, tools=None:
                                  first(messages)), Scripted.stream

        async def first(messages):
            Scripted.sent.append(json.dumps(messages, ensure_ascii=False))
            Scripted.stream = plain
            yield {"text": '<tool_call>{"name": "list_notes", "arguments": {}}</tool_call>'}
            yield {"done": True}
        Scripted.sent.clear()
        quietly(asyncio.run, llm_client.chat_turn(talk))
        check("not in the system prompt, nor in a failed check's output",
              len(Scripted.sent) == 2 and "Auto-verify" in Scripted.sent[1]
              and not any(KEY in body for body in Scripted.sent),
              str([len(Scripted.sent)] + [KEY in body for body in Scripted.sent]))
        check("and the conversation that is saved does not hold it either",
              KEY not in json.dumps(talk) and "{{env:PAYMENT_KEY}}" in json.dumps(talk))
        asyncio.run(providers.complete([{"role": "user", "content": f"title this: {KEY}"}], 10))
        check("nor a one-off request", KEY not in Scripted.sent[-1])
        with open(".env", "a", encoding="utf-8") as handle:
            handle.write("SERVICE=payments\nDB_USER=postgres\nAPP_PASSWORD=correcthorse\n"
                         "WEBHOOK=whk_9f8e7d6c5b4a\n")
        vault.forget_walk()
        said = [{"role": "user", "content": "rename the payments module, it uses postgres"},
                {"role": "user", "content": "log in with correcthorse and whk_9f8e7d6c5b4a"}]
        vault.hide_in(said)
        check("an ordinary word that a .env also holds stays a word in what the person says",
              said[0]["content"] == "rename the payments module, it uses postgres", said[0]["content"])
        check("a value named a secret, or that looks like one, does not",
              said[1]["content"] == "log in with {{env:APP_PASSWORD}} and {{env:WEBHOOK}}", said[1]["content"])
        check("nor what an Attacca agent is told first",
              KEY not in attacca._preamble(types.SimpleNamespace(address="x")))
    finally:
        providers._active, config.CHANNEL_ENABLED = was_active, was_context
        verify.pending, verify.run_pending = real
        os.chdir(WORK)
        vault.forget_walk()

finally:
    os.chdir(origin)
    shutil.rmtree(WORK, ignore_errors=True)
    shutil.rmtree(HOME, ignore_errors=True)

print()
if failures:
    print(f"{len(failures)} FAILURE(S): {failures}")
    sys.exit(1)
print("vault checks passed")
