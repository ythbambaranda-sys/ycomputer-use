"""Transports.

stdio : dependency-free front end (instant handshake), used by Claude Code, Gemini CLI, Codex, Claude Desktop...
http  : MCP Streamable HTTP via the official SDK, gated by a secret token; used for ChatGPT (through an HTTPS
        tunnel) and any remote client.
"""

from __future__ import annotations

import logging
import os
import secrets
import sys
import threading

from . import __version__
from .tools import BY_NAME, INSTRUCTIONS, RESOURCE, TOOLS, Dispatcher

log = logging.getLogger("ycomputer_use")

NAME = "ycomputer-use"
TITLE = "Ycomputer use"


def _boot_engine(cfg, dispatcher: Dispatcher, transport_note: str) -> None:
    try:
        from .engine import Engine

        engine = Engine(cfg)
        engine.transport_note = transport_note
        engine.start()
        if cfg.viewer:
            try:
                from .viewer import Viewer

                engine.viewer_url = Viewer(engine, cfg.viewer_port).start()
            except Exception:
                log.exception("live viewer failed to start")
        dispatcher.set_engine(engine)
        log.warning("ycomputer-use %s ready: agent desktop '%s'; live viewer %s", __version__,
                    engine.guard.agent_name, engine.viewer_url or "off")
    except SystemExit as e:
        dispatcher.fail(str(e))
    except Exception as e:  # noqa: BLE001
        log.exception("engine failed to start")
        dispatcher.fail(f"{type(e).__name__}: {e}")


def run(cfg) -> None:
    dispatcher = Dispatcher()
    note = "stdio" if cfg.transport == "stdio" else f"http {cfg.host}:{cfg.port}"
    threading.Thread(target=_boot_engine, args=(cfg, dispatcher, note), daemon=True, name="ycu-boot").start()
    if cfg.transport == "stdio":
        from .stdio_server import StdioServer

        StdioServer(dispatcher, NAME, TITLE, __version__).serve()  # until stdin is closed: the client is gone
    else:
        _run_http(cfg, dispatcher)
    # Exit at once, even if a long wait_for is still running. (An orderly exit can crash while it frees Windows' objects.)
    logging.shutdown()
    os._exit(0)


# --------------------------------------------------------------------------- HTTP


class TokenGate:
    """ASGI gate: require the secret as a Bearer token or as /mcp/<token> in the URL."""

    def __init__(self, app, token: str) -> None:
        self.app = app
        self.token = token
        self.prefix = f"/mcp/{token}"

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http":
            path = scope.get("path", "")
            if path == self.prefix or path.startswith(self.prefix + "/"):
                scope = dict(scope)
                scope["path"] = "/mcp" + path[len(self.prefix):]
                scope["raw_path"] = scope["path"].encode()
            else:
                auth = dict(scope.get("headers") or []).get(b"authorization", b"").decode("latin-1")
                if not secrets.compare_digest(auth, f"Bearer {self.token}"):
                    await send({"type": "http.response.start", "status": 401,
                                "headers": [(b"content-type", b"application/json"), (b"www-authenticate", b"Bearer")]})
                    await send({"type": "http.response.body", "body": b'{"error":"unauthorized"}'})
                    return
        await self.app(scope, receive, send)


def build_http_server(dispatcher: Dispatcher):
    import anyio
    import mcp_types as types
    from mcp.server.lowlevel import Server
    from mcp.shared.exceptions import MCPError

    tools = [
        types.Tool(
            name=t.name,
            title=t.annotations()["title"],
            description=t.description,
            input_schema=t.input_schema(),
            annotations=types.ToolAnnotations(read_only_hint=t.read_only, destructive_hint=not t.read_only,
                                              open_world_hint=False),
        )
        for t in TOOLS
    ]

    async def list_tools(ctx, params):
        return types.ListToolsResult(tools=tools)

    async def call_tool(ctx, params):
        result = await anyio.to_thread.run_sync(dispatcher.call, params.name, params.arguments or {})
        return types.CallToolResult.model_validate(result)

    async def list_resources(ctx, params):
        return types.ListResourcesResult(resources=[types.Resource.model_validate(RESOURCE)])

    async def read_resource(ctx, params):
        uri = str(params.uri)
        text = await anyio.to_thread.run_sync(dispatcher.read_resource, uri)
        if text is None:
            raise MCPError(-32002, f"Resource not found: {uri}")
        return types.ReadResourceResult(contents=[
            types.TextResourceContents(uri=uri, mime_type=RESOURCE["mimeType"], text=text)])

    return Server(NAME, version=__version__, title=TITLE, instructions=INSTRUCTIONS,
                  on_list_tools=list_tools, on_call_tool=call_tool,
                  on_list_resources=list_resources, on_read_resource=read_resource)


def _run_http(cfg, dispatcher: Dispatcher) -> None:
    import asyncio

    import uvicorn
    from mcp.server.transport_security import TransportSecuritySettings

    token = cfg.token or secrets.token_urlsafe(24)
    server = build_http_server(dispatcher)
    app = server.streamable_http_app(
        streamable_http_path="/mcp",
        transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
        host=cfg.host,
    )
    dispatcher.ready.wait(30)
    viewer = dispatcher.engine.viewer_url if dispatcher.engine else ""
    shown = "127.0.0.1" if cfg.host in ("0.0.0.0", "::") else cfg.host
    print("\n".join([
        "",
        "ycomputer-use is serving MCP over HTTP.",
        f"  Local URL (token in path):   http://{shown}:{cfg.port}/mcp/{token}",
        f"  or http://{shown}:{cfg.port}/mcp  with header  Authorization: Bearer {token}",
        "  ChatGPT needs a public HTTPS URL: run a tunnel, e.g.",
        f"      cloudflared tunnel --url http://localhost:{cfg.port}",
        f"  then add the connector URL  https://<tunnel-host>/mcp/{token}",
        "  Keep the token secret: anyone who has it can control this desktop.",
        f"  Live viewer: {viewer or 'off'}",
        "",
    ]), file=sys.stderr, flush=True)
    config = uvicorn.Config(TokenGate(app, token), host=cfg.host, port=cfg.port, log_config=None, access_log=False,
                            log_level=cfg.log_level.lower())
    asyncio.run(uvicorn.Server(config).serve())


def tool_schema(name: str) -> dict | None:
    spec = BY_NAME.get(name)
    return spec.input_schema() if spec else None
