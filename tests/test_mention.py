"""Ycomputer use has to come up when the user types @ in an AI app.

Apps that list MCP resources there (Claude Code in a terminal, Gemini CLI) take the entry from the server itself. The
Claude app lists personal agents; Antigravity and Codex (in the ChatGPT app) list plugins. Those files are in apps/, and
scripts/install.ps1 puts them in place.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path

import anyio
import pytest

from ycomputer_use import __version__, server
from ycomputer_use.tools import BY_NAME, RESOURCE, Dispatcher

ROOT = Path(__file__).resolve().parent.parent
AGENT = ROOT / "apps" / "claude" / "ycomputer-use.md"
PLUGIN = ROOT / "apps" / "antigravity" / "ycomputer-use"
SKILL = PLUGIN / "skills" / "ycomputer-use" / "SKILL.md"
CODEX = ROOT / "apps" / "codex" / "ycomputer-use"
EXE = ROOT / ".venv" / "Scripts" / "ycomputer-use.exe"

WINDOWS = "Windows on the agent desktop (1, front to back):\n  #1 \"Paint\""

CHILD = r"""
import threading
from ycomputer_use.stdio_server import StdioServer
from ycomputer_use.tools import Dispatcher

d = Dispatcher()
engine_up = threading.Event()

def call(name, args):
    if name == "status":  # the test's signal
        engine_up.set()
        return {"content": [{"type": "text", "text": "up"}], "isError": False}
    assert (name, args) == ("list_windows", {})
    engine_up.wait(20)
    return {"content": [{"type": "text", "text": WINDOWS}], "isError": False}

d.call = call
StdioServer(d, "ycomputer-use", "Ycomputer use", "0").serve()
""".replace("WINDOWS", repr(WINDOWS))


def ask(*messages: dict) -> list[dict]:
    """Send these to a stdio server, all at once, and return its answers in the order they came."""
    lines = "".join(json.dumps({"jsonrpc": "2.0", **m}) + "\n" for m in messages)
    p = subprocess.run([sys.executable, "-c", CHILD], input=lines.encode(), capture_output=True, timeout=40, check=True,
                       creationflags=subprocess.CREATE_NO_WINDOW)
    return [json.loads(x) for x in p.stdout.splitlines()]


def test_the_server_offers_one_entry_by_its_name():
    hello, listed = ask({"id": 1, "method": "initialize", "params": {"protocolVersion": "2025-11-25"}},
                        {"id": 2, "method": "resources/list"})
    assert "resources" in hello["result"]["capabilities"]  # apps don't ask for the list without this
    (entry,) = listed["result"]["resources"]
    assert entry["name"] == entry["title"] == "Ycomputer use" == server.TITLE
    assert entry["uri"].startswith("ycomputer:")  # what the user types after @ is looked up in the address too
    assert entry["description"]


def test_picking_it_tells_the_ai_what_to_use_and_what_is_there():
    p = subprocess.Popen([sys.executable, "-c", CHILD], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                         creationflags=subprocess.CREATE_NO_WINDOW)
    try:
        def send(**m):
            p.stdin.write((json.dumps({"jsonrpc": "2.0", **m}) + "\n").encode())
            p.stdin.flush()

        send(id=1, method="resources/read", params={"uri": RESOURCE["uri"]})
        send(id=2, method="ping")
        assert json.loads(p.stdout.readline())["id"] == 2  # waiting for the desktop holds nothing else up
        send(id=3, method="tools/call", params={"name": "status"})
        answers = {a["id"]: a for a in (json.loads(p.stdout.readline()) for _ in range(2))}
    finally:
        p.stdin.close()
        p.wait(10)
    (content,) = answers[1]["result"]["contents"]
    assert content["uri"] == RESOURCE["uri"] and content["mimeType"] == "text/plain"
    assert "ycomputer-use" in content["text"] and content["text"].endswith(WINDOWS)


def test_an_unknown_address_is_an_error():
    (answer,) = ask({"id": 1, "method": "resources/read", "params": {"uri": "ycomputer://other"}})
    assert answer["error"]["code"] == -32002 and "ycomputer://other" in answer["error"]["message"]


def test_the_http_server_offers_the_same():
    from mcp import Client
    from mcp.shared.exceptions import MCPError

    d = Dispatcher()
    d.call = lambda name, args: {"content": [{"type": "text", "text": WINDOWS}], "isError": False}

    async def go():
        async with Client(server.build_http_server(d)) as client:
            (entry,) = (await client.list_resources()).resources
            assert (str(entry.uri), entry.name, entry.mime_type) == (RESOURCE["uri"], "Ycomputer use", "text/plain")
            (content,) = (await client.read_resource(RESOURCE["uri"])).contents
            assert content.text.endswith(WINDOWS)
            with pytest.raises(MCPError, match="not found"):
                await client.read_resource("ycomputer://other")

    anyio.run(go)


def front(path: Path) -> tuple[dict[str, str], str]:
    """The simple `key: value` lines at the top of an agent or skill file, and the text below."""
    _, head, body = path.read_text(encoding="utf-8").split("---\n", 2)
    return dict(re.findall(r"^([a-z]\w*): *(.+)$", head, re.MULTILINE)), body


def test_the_claude_agent_has_the_name_the_user_looks_for():
    head, body = front(AGENT)
    assert head["name"] == server.TITLE and ":" not in head["name"]  # Claude Code skips a name with a colon
    assert head["description"] and ": " not in head["description"]  # that would be a second YAML key
    text = AGENT.read_text(encoding="utf-8")
    assert text.startswith("---\n")  # anything before it, and the file counts as documentation
    assert f"\n  - {server.NAME}:\n" in text and text.count("command: '{{COMMAND}}'") == 1
    assert len(body) > 500


def test_the_antigravity_plugin_has_it_too():
    plugin = json.loads((PLUGIN / "plugin.json").read_text(encoding="utf-8"))
    assert plugin["displayName"] == server.TITLE and plugin["name"] == PLUGIN.name and plugin["version"] == __version__
    assert re.fullmatch(r"[a-z0-9]+(-[a-z0-9]+)*", plugin["name"])
    head, body = front(SKILL)
    assert head["name"] == SKILL.parent.name  # Antigravity wants these the same
    assert f"`{server.NAME}` MCP server" in body


def test_the_codex_plugin_brings_the_tool_with_it():
    plugin = json.loads((CODEX / ".codex-plugin" / "plugin.json").read_text(encoding="utf-8"))
    shown = plugin["interface"]
    assert shown["displayName"] == server.TITLE and plugin["name"] == CODEX.name
    assert plugin["version"] == __version__  # Codex keeps a copy per version
    for path in (plugin["skills"], plugin["mcpServers"], shown["composerIcon"], shown["logo"]):
        assert path.startswith("./") and (CODEX / path).exists()
    assert len(shown["defaultPrompt"]) <= 3 and all(len(p) <= 128 for p in shown["defaultPrompt"])  # it cuts off the rest
    servers = json.loads((CODEX / ".mcp.json").read_text(encoding="utf-8"))["mcpServers"]
    assert servers == {server.NAME: {"command": "{{COMMAND}}", "args": [], "tool_timeout_sec": 600}}
    assert (CODEX / "skills" / "ycomputer-use" / "SKILL.md").read_bytes() == SKILL.read_bytes()


@pytest.mark.parametrize("path", [AGENT, SKILL], ids=["claude", "plugins"])
def test_the_texts_name_only_tools_that_exist(path):
    named = set(re.findall(r"`([a-z_]+)`", front(path)[1]))
    assert {"get_ui", "click", "watch", "wait_for"} <= named <= set(BY_NAME)


@pytest.mark.skipif(not EXE.exists(), reason="needs `uv sync`")
def test_setup_puts_everything_in_place_and_keeps_what_was_there(tmp_path):
    config = tmp_path / ".gemini" / "config" / "mcp_config.json"
    agent = tmp_path / ".claude" / "agents" / "ycomputer-use.md"
    listed = tmp_path / ".agents" / "plugins" / "marketplace.json"
    for path, text in ((config, '{"mcpServers": {"other": {"command": "o.exe", "args": ["\u00e9"]}}}'), (agent, "mine"),
                       (listed, '{"name": "mine", "plugins": [{"name": "other", "source": "./other"}]}')):
        path.parent.mkdir(parents=True)
        path.write_text(text, encoding="utf-8")
    system = Path(os.environ["SYSTEMROOT"]) / "System32"
    # this home folder only, and no `codex` to run: it would install into the real settings
    env = {k: v for k, v in os.environ.items() if k.upper() not in ("CLAUDE_CONFIG_DIR", "CODEX_HOME", "HOME", "PATH")} | {
        "USERPROFILE": str(tmp_path), "PATH": f"{system};{system / 'WindowsPowerShell' / 'v1.0'}"}
    for _ in range(2):  # a second time changes nothing more
        subprocess.run([str(system / "WindowsPowerShell" / "v1.0" / "powershell.exe"), "-NoProfile", "-ExecutionPolicy",
                        "Bypass", "-File", str(ROOT / "scripts" / "install.ps1"), "-ClaudeCode", "-Antigravity", "-Codex",
                        "-Gemini"], env=env, check=True, capture_output=True, timeout=60,
                       creationflags=subprocess.CREATE_NO_WINDOW)

    assert f"command: '{EXE}'" in agent.read_text(encoding="utf-8")
    servers = json.loads(config.read_text(encoding="utf-8"))["mcpServers"]
    assert servers == {"other": {"command": "o.exe", "args": ["\u00e9"]}, "ycomputer-use": {"command": str(EXE), "args": []}}
    settings = json.loads((tmp_path / ".gemini" / "settings.json").read_text(encoding="utf-8"))
    assert settings["mcpServers"]["ycomputer-use"] == {"command": str(EXE), "timeout": 600000}
    put = config.parent / "plugins" / "ycomputer-use"
    assert (put / "plugin.json").read_bytes() == (PLUGIN / "plugin.json").read_bytes()
    assert (put / "skills" / "ycomputer-use" / "SKILL.md").read_bytes() == SKILL.read_bytes()

    lists = json.loads(listed.read_text(encoding="utf-8"))
    assert lists["name"] == "mine" and [p["name"] for p in lists["plugins"]] == ["other", "ycomputer-use"]
    put = tmp_path / lists["plugins"][1]["source"]["path"]  # Codex starts from the folder that .agents is in
    assert (put / ".codex-plugin" / "plugin.json").read_bytes() == (CODEX / ".codex-plugin" / "plugin.json").read_bytes()
    assert json.loads((put / ".mcp.json").read_text(encoding="utf-8"))["mcpServers"]["ycomputer-use"]["command"] == str(EXE)


@pytest.mark.skipif(not EXE.exists(), reason="needs `uv sync`")
def test_setup_keeps_a_copy_of_what_it_changes(tmp_path):
    agent = tmp_path / ".claude" / "agents" / "ycomputer-use.md"
    agent.parent.mkdir(parents=True)
    agent.write_text("mine", encoding="utf-8")
    env = {k: v for k, v in os.environ.items() if k != "CLAUDE_CONFIG_DIR"} | {"USERPROFILE": str(tmp_path)}
    subprocess.run(["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File",
                    str(ROOT / "scripts" / "install.ps1"), "-ClaudeCode"],
                   env=env, check=True, capture_output=True, timeout=60, creationflags=subprocess.CREATE_NO_WINDOW)
    assert agent.with_name(agent.name + ".bak").read_text(encoding="utf-8") == "mine"
