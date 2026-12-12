"""Dependency-free MCP stdio transport (newline-delimited JSON-RPC 2.0).

Why not the SDK here? Importing the Python MCP SDK takes ~1 s, and some clients
(e.g. Codex) build the model's tool list as soon as a session starts, so a slow
handshake means the tools are silently missing. This front end answers
`initialize` and the lists in milliseconds while the desktop engine starts in
the background; tool calls and reading the resource wait for it.

It speaks the initialize-handshake protocol versions. Clients that first probe
the 2026 `server/discover` method get "method not found" and fall back to the
handshake, as the protocol intends.

It never leaves a read pending on a stdin pipe: see `_lines`.
"""

from __future__ import annotations

import concurrent.futures
import ctypes
import ctypes.wintypes as wt
import json
import logging
import msvcrt
import os
import sys
import threading
import time

from . import win32
from .tools import INSTRUCTIONS, RESOURCE, TOOLS, Dispatcher

log = logging.getLogger("ycomputer_use.stdio")

HANDSHAKE_VERSIONS = ("2024-11-05", "2025-03-26", "2025-06-18", "2025-11-25")
FILE_TYPE_PIPE = 3
PIPE_CLOSED = (109, 232)  # ERROR_BROKEN_PIPE, ERROR_NO_DATA: the client closed its end
POLL_FIRST = 0.001  # seconds between looks at stdin right after a message...
POLL_IDLE = 0.02  # ...growing to this while the client is quiet


class StdioServer:
    def __init__(self, dispatcher: Dispatcher, name: str, title: str, version: str) -> None:
        self.dispatcher = dispatcher
        self.info = {"name": name, "title": title, "version": version}
        # Keep a private handle to the real stdout for protocol messages, then point fd 1 and sys.stdout at stderr
        # so that a stray print() or a chatty native library can never corrupt the JSON-RPC stream.
        self._out = os.fdopen(os.dup(sys.stdout.fileno()), "wb", buffering=0)
        try:
            os.dup2(sys.stderr.fileno(), sys.stdout.fileno())
        except OSError:
            pass
        sys.stdout = sys.stderr
        self._in = sys.stdin.buffer
        self._write_lock = threading.Lock()
        self._pool = concurrent.futures.ThreadPoolExecutor(max_workers=4, thread_name_prefix="ycu-call")
        self._inflight: dict = {}
        self._cancelled: set = set()
        self._tools = [t.to_mcp() for t in TOOLS]

    # ------------------------------------------------------------------ io
    def send(self, obj: dict) -> None:
        data = json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8") + b"\n"
        with self._write_lock:
            try:
                self._out.write(data)
                self._out.flush()
            except OSError:
                pass  # client went away

    def _lines(self):
        """Yield stdin's lines without ever leaving a read pending on a pipe.

        A synchronous read on a pipe holds the handle until it returns, i.e. until the client next sends something,
        and every other call on that handle waits behind it. A DLL that starts its own C runtime makes such a call
        (fstat() on stdin asks PeekNamedPipe; numpy's OpenBLAS does it while the engine starts), so the engine's
        start hung for as long as the client said nothing - Antigravity says nothing after the handshake until its
        first tool call. So wait with PeekNamedPipe, which returns at once, and read only what has arrived.
        """
        fd = self._in.fileno()
        handle = msvcrt.get_osfhandle(fd)
        if win32.GetFileType(handle) != FILE_TYPE_PIPE:
            yield from self._in  # a file or the console: reading it doesn't wait on the client
            return
        avail = wt.DWORD()
        buf = b""
        pause = POLL_FIRST
        first = True
        while True:
            if not win32.PeekNamedPipe(handle, None, 0, None, ctypes.byref(avail), None):
                if first and ctypes.get_last_error() not in PIPE_CLOSED:
                    yield from self._in  # a pipe we can't peek into: read it the plain way
                    return
                break  # the client has gone
            first = False
            if not avail.value:
                time.sleep(pause)
                pause = min(pause * 2, POLL_IDLE)
                continue
            pause = POLL_FIRST
            data = os.read(fd, avail.value)  # returns at once: this much is waiting
            if not data:
                break
            if b"\n" not in data:
                buf += data
                continue
            *lines, buf = (buf + data).split(b"\n")
            yield from lines
        if buf:
            yield buf

    def serve(self) -> None:
        for raw in self._lines():
            line = raw.strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except ValueError:
                self.send({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}})
                continue
            for m in msg if isinstance(msg, list) else [msg]:
                if isinstance(m, dict):
                    try:
                        self.handle(m)
                    except Exception:  # noqa: BLE001
                        log.exception("failed to handle message")

    # ------------------------------------------------------------------ protocol
    def handle(self, msg: dict) -> None:
        method = msg.get("method")
        if method is None:
            return  # a response to a request we never send
        params = msg.get("params") or {}
        if "id" not in msg:  # notification
            if method == "notifications/cancelled":
                rid = params.get("requestId")
                if rid in self._inflight:
                    self._cancelled.add(rid)
                    self.dispatcher.interrupt()
            return
        mid = msg["id"]
        if method == "tools/call":
            self._inflight[mid] = params.get("name")
            self._pool.submit(self._call, mid, params)
            return
        if method == "resources/read":
            self._pool.submit(self._read, mid, params)
            return
        if method == "initialize":
            requested = params.get("protocolVersion")
            version = requested if requested in HANDSHAKE_VERSIONS else HANDSHAKE_VERSIONS[-1]
            result = {"protocolVersion": version, "capabilities": {"tools": {"listChanged": False}, "resources": {}},
                      "serverInfo": self.info, "instructions": INSTRUCTIONS}
        elif method == "ping":
            result = {}
        elif method == "tools/list":
            result = {"tools": self._tools}
        elif method == "resources/list":
            result = {"resources": [RESOURCE]}
        elif method == "resources/templates/list":
            result = {"resourceTemplates": []}
        elif method == "prompts/list":
            result = {"prompts": []}
        elif method == "logging/setLevel":
            result = {}
        else:
            self.send({"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": f"Method not found: {method}"}})
            return
        self.send({"jsonrpc": "2.0", "id": mid, "result": result})

    def _call(self, mid, params: dict) -> None:
        try:
            result = self.dispatcher.call(str(params.get("name", "")), params.get("arguments") or {})
        except Exception as e:  # noqa: BLE001
            log.exception("tool call failed")
            result = {"content": [{"type": "text", "text": f"Internal error: {e}"}], "isError": True}
        finally:
            self._inflight.pop(mid, None)
        if mid in self._cancelled:
            self._cancelled.discard(mid)
            return  # the client cancelled this request: no response, per the spec
        self.send({"jsonrpc": "2.0", "id": mid, "result": result})

    def _read(self, mid, params: dict) -> None:
        uri = str(params.get("uri", ""))
        text = self.dispatcher.read_resource(uri)
        if text is None:
            self.send({"jsonrpc": "2.0", "id": mid, "error": {"code": -32002, "message": f"Resource not found: {uri}"}})
            return
        contents = [{"uri": uri, "mimeType": RESOURCE["mimeType"], "text": text}]
        self.send({"jsonrpc": "2.0", "id": mid, "result": {"contents": contents}})
