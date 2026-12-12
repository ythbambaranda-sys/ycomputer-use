"""The stdio front end must never leave a read pending on stdin.

On Windows a synchronous read on a pipe locks the handle: any other thread that touches the handle meanwhile waits
until that read returns, i.e. until the client sends something. The C runtime of a freshly loaded DLL does touch it
(its fstat() on stdin calls PeekNamedPipe; numpy's OpenBLAS starts one), so with a client that goes quiet after the
handshake (Antigravity) the engine's start hung until the first tool call.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import threading
import time

import pytest

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="Windows pipes")

PROBE_CHILD = r"""
import ctypes, sys, threading, time
from ycomputer_use.stdio_server import StdioServer
from ycomputer_use.tools import Dispatcher

k32 = ctypes.WinDLL("kernel32")
k32.GetStdHandle.restype = ctypes.c_void_p
k32.PeekNamedPipe.argtypes = [ctypes.c_void_p] + [ctypes.c_void_p] + [ctypes.c_uint32] + [ctypes.c_void_p] * 3

def probe():
    time.sleep(0.5)  # serve() is waiting for the client by now
    t = time.monotonic()
    avail = ctypes.c_uint32()
    # What a starting C runtime does with stdin: fstat() on a pipe asks PeekNamedPipe how much is waiting.
    k32.PeekNamedPipe(k32.GetStdHandle(-10), None, 0, None, ctypes.byref(avail), None)
    sys.stderr.write("probe %.3f\n" % (time.monotonic() - t))
    sys.stderr.flush()

threading.Thread(target=probe, daemon=True).start()
StdioServer(Dispatcher(), "t", "t", "0").serve()
"""

PLAIN_CHILD = r"""
from ycomputer_use.stdio_server import StdioServer
from ycomputer_use.tools import Dispatcher
StdioServer(Dispatcher(), "t", "t", "0").serve()
"""


def _readline(stream, timeout: float) -> bytes | None:
    got: list[bytes] = []
    t = threading.Thread(target=lambda: got.append(stream.readline()), daemon=True)
    t.start()
    t.join(timeout)
    return got[0] if got else None


def _spawn(code: str, stdin) -> subprocess.Popen:
    return subprocess.Popen([sys.executable, "-c", code], stdin=stdin, stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, creationflags=subprocess.CREATE_NO_WINDOW)


def test_stdin_stays_free_while_waiting_for_the_client():
    p = _spawn(PROBE_CHILD, subprocess.PIPE)
    try:
        line = _readline(p.stderr, 10)
        assert line and line.startswith(b"probe"), f"PeekNamedPipe on stdin hung while the server waited: {line!r}"
        assert float(line.split()[1]) < 1.0

        # Messages still come through whole, also when a line arrives in pieces or two arrive at once.
        p.stdin.write(b'{"jsonrpc":"2.0","id":1,"me')
        p.stdin.flush()
        time.sleep(0.1)
        p.stdin.write(b'thod":"ping"}\n\n{"jsonrpc":"2.0","id":2,"method":"tools/list"}\n')
        p.stdin.flush()
        assert json.loads(_readline(p.stdout, 5)) == {"jsonrpc": "2.0", "id": 1, "result": {}}
        listed = json.loads(_readline(p.stdout, 5))
        assert listed["id"] == 2 and len(listed["result"]["tools"]) > 10

        # A last line without a newline still counts, and closing stdin ends serve().
        p.stdin.write(b'{"jsonrpc":"2.0","id":3,"method":"ping"}')
        p.stdin.close()
        assert json.loads(_readline(p.stdout, 5))["id"] == 3
        assert p.wait(10) == 0
    finally:
        if p.poll() is None:
            p.kill()


def test_stdin_from_a_file_still_works():
    fd, path = tempfile.mkstemp(suffix=".jsonl")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(b'{"jsonrpc":"2.0","id":1,"method":"ping"}\n{"jsonrpc":"2.0","id":2,"method":"ping"}')
        with open(path, "rb") as stdin:
            p = _spawn(PLAIN_CHILD, stdin)
            try:
                out, _ = p.communicate(timeout=15)
            finally:
                if p.poll() is None:
                    p.kill()
        assert [json.loads(x)["id"] for x in out.splitlines()] == [1, 2]
        assert p.returncode == 0
    finally:
        os.remove(path)
