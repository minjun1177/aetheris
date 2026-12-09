"""`/mcp disable <name>` keeps one server off across sessions; `/mcp enable` undoes it.

The choice goes into `MCP_DISABLED` in settings.json, never into the server's
own file - that may be a project's or a plugin's. A server its own file turns
off is left to that file.
"""
import asyncio
import contextlib
import io
import json
import os
import shutil
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
HOME = tempfile.mkdtemp(prefix="mcpdisable-home-")
os.environ["AETHERIS_HOME"] = HOME

from aetheris import config          # noqa: E402
config.SAVE_CHAT_HISTORY = False
config.MCP_ENABLED = True
config.CLAUDE_COMPAT = False

from aetheris import app, mcp_client          # noqa: E402

failures = []


def check(label, ok, extra=""):
    if not ok:
        failures.append(label)
    print(f"  [{'ok  ' if ok else 'FAIL'}] {label}{f'  {extra}' if extra else ''}")


class Chat:
    pass


chat = Chat()
chat.messages, chat.session_id, chat.mcp_servers = [{"role": "system", "content": "s"}], None, []


def run(line):
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        asyncio.run(app._slash_command(chat, line, line.lower()))
    return out.getvalue()


# Servers that fail at once: no process to wait for, and none is needed to see
# whether a server was started or kept off.
missing = {"command": os.path.join(HOME, "no-such-program")}
with open(mcp_client.USER_CONFIG_FILE, "w", encoding="utf-8") as f:
    json.dump({"mcpServers": {"alpha": missing, "beta": missing,
                              "gamma": dict(missing, disabled=True)}}, f)

cwd = os.getcwd()
os.chdir(HOME)
try:
    mcp_client.load_servers(force=True)
    mcp_client.connect_all()

    print("--- disable ---")
    out = run("/mcp disable alpha")
    alpha = mcp_client.get_server("alpha")
    check("the server is off now", alpha.state == "disabled", alpha.state)
    check("and listed in MCP_DISABLED", config.MCP_DISABLED == ["alpha"], str(config.MCP_DISABLED))
    with open(config.SETTINGS_FILE, encoding="utf-8") as f:
        check("which settings.json keeps", json.load(f).get("MCP_DISABLED") == ["alpha"])
    with open(mcp_client.USER_CONFIG_FILE, encoding="utf-8") as f:
        check("its own file is untouched", "disabled" not in json.load(f)["mcpServers"]["alpha"])
    check("the reply says how to undo it", "/mcp enable alpha" in out, out)

    out = run("/mcp")
    check("/mcp says how to turn it back on", "/mcp enable alpha turns it on" in out, out)
    check("and why one its own file turns off is off", "switched off in" in out)
    mcp_client.load_servers(force=True)
    check("a reload keeps it off", mcp_client.get_server("alpha").state == "disabled")
    check("and leaves the others alone", mcp_client.get_server("beta").state != "disabled")

    out = run("/mcp disable alpha")
    check("turning it off again says it already is", "already off" in out, out)
    out = run("/mcp connect alpha")
    check("connecting a server that is off says how to turn it on",
          "/mcp enable alpha turns it on" in out, out)
    from aetheris import tui  # noqa: E402
    offered = [row[1] for row in tui._dynamic("/mcp", "/mcp enable ")]
    check("/mcp enable completes the servers that are off",
          "/mcp enable alpha" in offered and "/mcp enable beta" not in offered, offered)
    offered = [row[1] for row in tui._dynamic("/mcp", "/mcp disable ")]
    check("/mcp disable completes the ones that are not",
          "/mcp disable beta" in offered and "/mcp disable alpha" not in offered, offered)

    print("\n--- enable ---")
    out = run("/mcp enable alpha")
    alpha = mcp_client.get_server("alpha")
    check("it is tried again", alpha.state == "failed", alpha.state)
    check("and no longer listed", config.MCP_DISABLED == [], str(config.MCP_DISABLED))

    out = run("/mcp enable gamma")
    check("a server its own file turns off stays off",
          mcp_client.get_server("gamma").state == "disabled")
    check("and the reply names that file", mcp_client.USER_CONFIG_FILE in out, out)

    run("/mcp disable gamma")
    out = run("/mcp enable gamma")
    check("one off in both places is not reported on", "is switched off in its own file" in out
          and mcp_client.get_server("gamma").state == "disabled", out)
    check("and leaves the list", "gamma" not in config.MCP_DISABLED, str(config.MCP_DISABLED))

    out = run("/mcp disable nobody")
    check("an unknown name is refused", "No MCP server named 'nobody'" in out, out)
    out = run("/mcp disable")
    check("and no name gets the usage", "Usage: /mcp disable" in out, out)
finally:
    mcp_client.shutdown()
    os.chdir(cwd)
    shutil.rmtree(HOME, ignore_errors=True)

print()
if failures:
    print(f"{len(failures)} FAILURE(S): {failures}")
    sys.exit(1)
print("mcp disable checks passed")
