"""In-memory feed of what the agent is doing, shared with the live viewer."""

from __future__ import annotations

import asyncio
import itertools
import threading
import time
from collections import deque
from typing import Any


def summarize_args(args: dict[str, Any], limit: int = 160) -> str:
    parts = []
    for k, v in args.items():
        if v in (None, "", -1, 0, False) and k not in ("x", "y"):
            continue
        if k in ("x", "y") and v == -1:
            continue
        if isinstance(v, str):
            s = v if len(v) <= 60 else v[:57] + "..."
            parts.append(f"{k}={s!r}")
        elif isinstance(v, list):
            parts.append(f"{k}=[{len(v)} items]")
        else:
            parts.append(f"{k}={v}")
    text = ", ".join(parts)
    return text if len(text) <= limit else text[: limit - 3] + "..."


class Activity:
    def __init__(self, maxlen: int = 400) -> None:
        self._items: deque[dict] = deque(maxlen=maxlen)
        self._lock = threading.Lock()
        self._ids = itertools.count(1)
        self._subs: list[tuple[asyncio.AbstractEventLoop, asyncio.Queue]] = []
        self.current: dict | None = None
        self.dropped = False  # the client gave up on a call and hasn't made another one since
        self._ended = 0.0  # see last_busy()
        self.counts = {"ok": 0, "blocked": 0, "error": 0}
        self.markers: deque[tuple[float, int, int, str]] = deque(maxlen=20)  # (time, sx, sy, kind)

    # ------------------------------------------------------------------ publishing
    def _publish(self, item: dict) -> None:
        with self._lock:
            self._items.append(item)
            subs = list(self._subs)
        for loop, q in subs:
            try:
                loop.call_soon_threadsafe(q.put_nowait, item)
            except RuntimeError:
                pass

    def start(self, tool: str, args: dict[str, Any]) -> dict:
        item = {
            "type": "action",
            "id": next(self._ids),
            "tool": tool,
            "args": summarize_args(args),
            "status": "running",
            "t": time.time(),
            "ms": 0,
            "summary": "",
        }
        self.current = item
        self.dropped = False
        self._publish(dict(item))
        return item

    def finish(self, item: dict, status: str, summary: str = "", point: tuple[int, int] | None = None) -> None:
        item["status"] = status
        item["ms"] = int((time.time() - item["t"]) * 1000)
        item["summary"] = summary[:400]
        if point:
            item["point"] = list(point)
            self.markers.append((time.monotonic(), point[0], point[1], item["tool"]))
        if status in self.counts:
            self.counts[status] += 1
        if item["tool"] != "watch":
            self._ended = time.monotonic()
        if self.current is item:
            self.current = None
        self._publish(dict(item))

    def last_busy(self) -> float:
        """When a call was last running (time.monotonic), which is now if one is. Watching doesn't count: that can go on
        for minutes in which the AI does nothing to the desktop."""
        running = self.current
        return time.monotonic() if running and running["tool"] != "watch" else self._ended

    def note(self, text: str, level: str = "info") -> None:
        self._publish({"type": "note", "id": next(self._ids), "level": level, "text": text, "t": time.time()})

    # ------------------------------------------------------------------ subscribing
    def recent(self, n: int = 100) -> list[dict]:
        with self._lock:
            return list(self._items)[-n:]

    def subscribe(self, loop: asyncio.AbstractEventLoop) -> asyncio.Queue:
        q: asyncio.Queue = asyncio.Queue(maxsize=1000)
        with self._lock:
            self._subs.append((loop, q))
        return q

    def unsubscribe(self, q: asyncio.Queue) -> None:
        with self._lock:
            self._subs = [(l, x) for (l, x) in self._subs if x is not q]
