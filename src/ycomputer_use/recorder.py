"""Looks at one monitor about 30 times a second for as long as the AI keeps watching (see watch.py).

Everything stays in memory and nothing is written to disk: small summaries of the last looks, and about ten pictures a
second while something moves. The thread ends by itself, and forgets all of it, when the AI stops asking.

The rules for screenshots apply to every single look: only the agent desktop, never during a switch to another one,
never Task View, nothing while the user has paused the agent. On top of that, whatever was seen in the moment before one
of these began is thrown away, because Windows needs a few hundredths of a second to say so.
"""

from __future__ import annotations

import io
import logging
import math
import threading
import time
from collections import deque
from dataclasses import dataclass, replace

import mss
import numpy as np
from PIL import Image

from . import capture, footage, vdesktop, win32
from .footage import CELL, MIN_CELLS, NOISE, Box
from .windows import OWN_HWNDS, SHELL_CLASSES

log = logging.getLogger("ycomputer_use.recorder")

RATE, CALM_RATE, CALM_AFTER = 30.0, 12.0, 3.0  # looks per second; fewer once nothing has moved for a while
KEEP_EVERY = 0.095  # seconds between two kept pictures
LOOKS = 3000  # looks that are remembered: 100 s at full speed
PICTURE_BYTES = 128 * 2**20  # pictures that are remembered: a minute or more
IDLE_STOP = 60.0  # seconds without a call after which the AI is no longer interested
SAFETY = 0.35  # nothing younger than this is given out, and this much is forgotten when the user leaves
LAYOUTS = 3000  # window layouts that are remembered (while the watched window is dragged, there is a new one at every look)


@dataclass(frozen=True)
class Pane:
    """A window as it lies on the watched monitor, in pixels from the monitor's top left corner."""

    hwnd: int
    pid: int
    kind: str  # app | client (the AI's own window) | shell (taskbar, wallpaper)
    rect: Box


@dataclass
class Layout:
    """The visible windows, front to back, from a moment on."""

    at: float
    panes: tuple[Pane, ...]
    _seen: np.ndarray | None = None

    def find(self, hwnd: int) -> Pane | None:
        return next((p for p in self.panes if p.hwnd == hwnd), None)

    def owners(self, shape: tuple[int, int], cell: int) -> np.ndarray:
        """For each cell, which of the panes is in front there (-1 = none)."""
        out = np.full(shape, -1, np.int16)
        for i in range(len(self.panes) - 1, -1, -1):
            left, top, right, bottom = (max(0, round(v / cell)) for v in self.panes[i].rect)
            out[top:bottom, left:right] = i
        return out

    def seen(self, shape: tuple[int, int], cell: int) -> np.ndarray:
        """For each cell, the window in front there."""
        if self._seen is None:
            self._seen = np.array([p.hwnd for p in self.panes] + [0], np.int64)[self.owners(shape, cell)]
        return self._seen


@dataclass
class Hold:
    """A stretch in which nothing was watched."""

    start: float
    end: float | None
    why: str  # paused | other_desktop | task_view | locked


class Tape:
    """The last looks and pictures. One thread writes, others read copies."""

    def __init__(self, shape: tuple[int, int], size: int = LOOKS, weight: int = PICTURE_BYTES) -> None:
        self.shape = shape
        self.size, self.most = size, weight
        self._lock = threading.Lock()
        self._first = self._n = 0  # looks _first.._n-1 are there; look i is at i % size
        self._t = np.zeros(size)
        self._cells = np.zeros((size, *shape, 3), np.uint8)
        self._change = np.zeros((size, *shape), np.uint8)
        self._pictures: deque[tuple[float, bytes, tuple[int, int]]] = deque()  # time, JPEG, where the mouse pointer was
        self._weight = 0

    # ------------------------------------------------------------------ writing
    def add(self, t: float, cells: np.ndarray, change: np.ndarray) -> None:
        with self._lock:
            i = self._n % self.size
            self._t[i], self._cells[i], self._change[i] = t, cells, change
            self._n += 1
            self._first = max(self._first, self._n - self.size)

    def keep(self, t: float, picture: bytes, pointer: tuple[int, int] = (-1, -1)) -> None:
        with self._lock:
            self._pictures.append((t, picture, pointer))
            self._weight += len(picture)
            while self._weight > self.most and len(self._pictures) > 1:
                self._weight -= len(self._pictures.popleft()[1])

    def forget_after(self, t: float) -> None:
        with self._lock:
            while self._n > self._first and self._t[(self._n - 1) % self.size] > t:
                self._n -= 1
                self._cells[self._n % self.size] = 0
            while self._pictures and self._pictures[-1][0] > t:
                self._weight -= len(self._pictures.pop()[1])

    def clear(self) -> None:
        with self._lock:
            self._first = self._n = self._weight = 0
            self._pictures.clear()
            self._t, self._cells, self._change = self._t[:0], self._cells[:0], self._change[:0]

    # ------------------------------------------------------------------ reading
    def _range(self, since: float, until: float) -> np.ndarray:
        if self._n == self._first:
            return np.zeros(0, int)
        order = np.arange(self._first, self._n) % self.size
        t = self._t[order]
        return order[np.searchsorted(t, since):np.searchsorted(t, until, "right")]

    def looks(self, since: float, until: float = math.inf) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
        """(times, change, cells)"""
        with self._lock:
            at = self._range(since, until)
            return self._t[at], self._change[at], self._cells[at]

    def changes(self, since: float, until: float = math.inf) -> tuple[np.ndarray, np.ndarray]:
        with self._lock:
            at = self._range(since, until)
            return self._t[at], self._change[at]

    def span(self) -> tuple[float, float]:
        """(oldest, newest) look."""
        with self._lock:
            if self._n == self._first:
                return 0.0, 0.0
            return float(self._t[self._first % self.size]), float(self._t[(self._n - 1) % self.size])

    def times(self, since: float, until: float = math.inf) -> np.ndarray:
        """When pictures were kept."""
        with self._lock:
            return np.array([p[0] for p in self._pictures if since <= p[0] <= until])

    def picture(self, t: float, mode: str = "RGB") -> tuple[Image.Image, tuple[int, int]]:
        """The picture from exactly this time (as given by times) and where the mouse pointer was, from its top left corner."""
        with self._lock:
            found = next((p for p in self._pictures if p[0] == t), None)
        if found is None:
            raise KeyError(t)
        image = Image.open(io.BytesIO(found[1]))
        image.draft(mode, image.size)  # grey ones are much quicker to read
        return image.convert(mode), found[2]


def on_monitor(mon: capture.Monitor, rect: Box) -> Box | None:
    """A window's rectangle in pixels from the monitor's top left corner, or None if hardly anything of it is on it."""
    l, t, r, b = rect
    l, t = max(0, l - mon.left), max(0, t - mon.top)
    r, b = min(mon.width, r - mon.left), min(mon.height, b - mon.top)
    return (l, t, r, b) if r - l >= 8 and b - t >= 8 else None


def visible_panes(mon: capture.Monitor, client_pids) -> tuple[Pane, ...]:
    """What lies on the monitor, front to back. Click-through windows (game overlays) count as what is behind them."""
    out = []
    for hwnd in win32.enum_windows():
        if hwnd in OWN_HWNDS or not win32.IsWindowVisible(hwnd) or win32.IsIconic(hwnd) or win32.is_cloaked(hwnd):
            continue
        ex = win32.ex_style(hwnd)
        if ex & win32.WS_EX_TRANSPARENT and ex & win32.WS_EX_LAYERED:
            continue
        rect = on_monitor(mon, win32.window_rect(hwnd))
        if rect is None:
            continue
        cls, pid = win32.class_name(hwnd), win32.window_pid(hwnd)
        shell = cls in SHELL_CLASSES or cls in ("Progman", "WorkerW")
        out.append(Pane(hwnd, pid, "shell" if shell else "client" if pid in client_pids else "app", rect))
    return tuple(out)


class Recorder(threading.Thread):
    """The thread that looks. `sentinel` returns a window that is certainly on the agent desktop (see guard.py)."""

    def __init__(self, guard, monitor: capture.Monitor, sentinel, client_pids) -> None:
        super().__init__(daemon=True, name="ycu-recorder")
        self.guard, self.monitor, self.client_pids = guard, monitor, client_pids
        self._find_sentinel = sentinel
        self.scale = footage.reduction(monitor.width)
        self.cell = self.scale * CELL  # pixels per cell
        self.shrink = 2 if monitor.width >= 3000 else 1  # kept pictures of huge screens are half as wide
        shape = tuple(math.ceil(math.ceil(n / self.scale) / CELL) for n in (monitor.height, monitor.width))
        self.tape = Tape(shape)
        self.layouts: list[Layout] = []
        self.holds: list[Hold] = []
        self.calls = 0  # calls of the AI that are being answered right now
        self.last_call = time.perf_counter()
        self.follow = 0  # the window that is watched (set by watch.py): where it lies is checked at every single look
        self.ended = ""  # why it stopped by itself: idle | display
        self.ready = threading.Event()  # the first picture is there
        self._quit = threading.Event()

    # ------------------------------------------------------------------ used by watch.py
    def stop(self) -> None:
        self._quit.set()

    def layout(self, t: float) -> Layout:
        """What the screen looked like at this time."""
        all_ = list(self.layouts)
        return next((x for x in reversed(all_) if x.at <= t), all_[0] if all_ else Layout(0.0, ()))

    def settled(self, t: float, hwnd: int = 0) -> float:
        """Since when the windows had been lying as they did at this time (small ones don't count, except for `hwnd`).

        Every layout before is compared with the one at t, not with the next one: a window dragged in small steps has moved
        a long way in the end.
        """
        all_ = [x for x in list(self.layouts) if x.at <= t] or list(self.layouts)[:1]
        if not all_:
            return 0.0
        shape = self.tape.shape
        pane = all_[-1].find(hwnd)
        now = all_[-1].seen(shape, self.cell)
        for x, before in zip(all_[::-1], all_[-2::-1]):
            same = pane is None or (there := before.find(hwnd)) is not None and there.rect == pane.rect
            if not same or (before.seen(shape, self.cell) != now).mean() > 0.04:
                return x.at
        return all_[0].at

    # ------------------------------------------------------------------ the thread
    def run(self) -> None:
        vdesktop.ensure_com()
        with self.guard.lock:
            self.guard.watching.append(self.monitor)  # the user sees a sign on it for as long as that is so (overlay.py)
        try:
            while not self._quit.is_set():
                try:
                    with mss.MSS() as screen:
                        self._watch(screen)
                except Exception as e:  # noqa: BLE001 - a locked PC or a UAC prompt: nothing to see until it is over
                    log.info("can't look at the screen: %s", e)
                    self._hold("locked")
                    self._quit.wait(0.5)
        finally:
            with self.guard.lock:
                self.guard.watching.remove(self.monitor)
            self.tape.clear()
            self.layouts.clear()

    def _watch(self, screen) -> None:
        mon = self.monitor
        box = {"left": mon.left, "top": mon.top, "width": mon.width, "height": mon.height}
        before = None
        sentinel = 0
        next_look = next_layout = next_check = 0.0
        moved = time.perf_counter()
        kept, fresh, usual = 0.0, True, 0.0
        while not self._quit.is_set():
            now = time.perf_counter()
            if now < next_look:
                time.sleep(next_look - now)
                now = time.perf_counter()
            if not self.calls and now - self.last_call > IDLE_STOP:
                self.ended = "idle"
                self._quit.set()
                return
            if now >= next_check:
                next_check = now + 1.0
                sentinel = self._find_sentinel()
                if mon not in capture.monitors():  # another resolution, or unplugged: start afresh
                    self.ended = "display"
                    self._quit.set()
                    return
            why = self._hidden(sentinel)
            if why:
                self._hold(why)
                before, next_look = None, now + 0.1
                continue
            if now >= next_layout:
                next_layout = now + 0.2
                panes = visible_panes(mon, self.client_pids)
                if not self.layouts or self.layouts[-1].panes != panes:
                    self.layouts.append(Layout(now, panes))
            elif self.follow:
                self._keep_up(self.follow, now)
            del self.layouts[:-LAYOUTS]
            shot = screen.grab(box)
            t = time.perf_counter()
            if not self.guard.refresh_desktop(sentinel):  # the user left while the picture was taken
                before, next_look = None, t
                continue
            if self.holds and self.holds[-1].end is None:
                self.holds[-1].end = t
                fresh = True
            small = Image.frombuffer("RGBX", shot.size, shot.raw, "raw", "RGBX", 0, 1).reduce(self.scale)
            cells, change = footage.look(small, before)
            before = small
            self.tape.add(t, cells, change)
            count, level = int((change >= NOISE).sum()), float(change.mean())
            if count >= MIN_CELLS:
                moved = t
            fresh = fresh or count > 0  # something new since the picture that was kept last
            wait = KEEP_EVERY if count >= MIN_CELLS else 0.5
            jump = level >= 4 + 2.5 * usual  # the first picture of a new shot
            usual += (level - usual) * 0.1
            if fresh and (t - kept >= wait or jump and t - kept >= 0.03):
                picture = Image.frombuffer("RGB", shot.size, shot.raw, "raw", "BGRX", 0, 1)
                if self.shrink > 1:
                    picture = picture.reduce(self.shrink)
                out = io.BytesIO()
                picture.save(out, "JPEG", quality=78)
                x, y = win32.cursor_pos()
                self.tape.keep(t, out.getvalue(), ((x - mon.left) // self.shrink, (y - mon.top) // self.shrink))
                kept, fresh = t, False
                self.ready.set()
            next_look = max(now + 1 / (RATE if t - moved < CALM_AFTER else CALM_RATE), time.perf_counter())

    def _keep_up(self, hwnd: int, now: float) -> None:
        """Notice at once that the watched window is being moved or resized. The others are only looked at every 0.2 s, and
        in that time the first steps of a drag would pass for a cut in the video."""
        last = self.layouts[-1] if self.layouts else None
        pane = last.find(hwnd) if last else None
        if pane is None:
            return
        rect = on_monitor(self.monitor, win32.window_rect(hwnd))
        if rect is not None and rect != pane.rect:
            self.layouts.append(Layout(now, tuple(replace(p, rect=rect) if p is pane else p for p in last.panes)))

    def _hidden(self, sentinel: int) -> str:
        """Why the agent may not look right now ('' = it may)."""
        g = self.guard
        if g.user_paused:
            return "paused"
        if not g.refresh_desktop(sentinel) or g.last_switch + 0.6 > time.monotonic():
            return g.hidden_by() or "other_desktop"
        return ""

    def _hold(self, why: str) -> None:
        if self.holds and self.holds[-1].end is None:
            return
        now = time.perf_counter()
        self.tape.forget_after(now - SAFETY)
        self.holds.append(Hold(now - SAFETY, None, why))
        del self.holds[:-100]
