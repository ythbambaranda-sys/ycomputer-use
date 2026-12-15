"""The computer-use engine. All desktop work runs on one worker thread (COM MTA).

Each public method returns a `Result` (text + optional images). Actions also
report what changed on screen (windows opened/closed, focus, titles), so the
model gets live feedback without having to take another screenshot.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import json
import logging
import os
import threading
import time
from dataclasses import dataclass, field
from functools import partial

from . import __version__, capture, ocr, vdesktop
from . import win32
from .activity import Activity
from .capture import View
from .events import EventMonitor, InputMonitor
from .guard import ActionLock, Blocked, Guard
from .inputs import Keyboard, Mouse, parse_key, parse_sequence, MODIFIER_VKS
from .overlay import Overlay
from .uia import UIA, Node, Renderer
from .windows import (OWN_HWNDS, POPUP_CLASSES, TASKBAR_OFF_LIMITS, Clipboard, Desk, ToolFailure, Win,
                      ensure_not_blocked_window)

log = logging.getLogger("ycomputer_use")

SEARCH_PROCESSES = {"startmenuexperiencehost.exe", "searchhost.exe", "searchapp.exe"}
TASK_VIEW_BUTTON = "TaskViewButton"  # AutomationId on the Windows 11 taskbar


@dataclass
class Result:
    text: str
    images: list[tuple[bytes, str]] = field(default_factory=list)
    point: tuple[int, int] | None = None
    is_error: bool = False

    @property
    def summary(self) -> str:
        return self.text.splitlines()[0] if self.text else ""


@dataclass
class Spot:
    """Text read off the screen (OCR) in a window: how apps that draw their own controls get found and clicked."""

    text: str  # the words that matched, as read
    line: str  # the whole line they are part of
    exact: bool
    box: tuple[int, int, int, int]  # screen pixels
    win: Win

    @property
    def point(self) -> tuple[int, int]:
        l, t, r, b = self.box
        return (l + r) // 2, (t + b) // 2


@dataclass(frozen=True)
class WindowPicture:
    """What the last screenshot(window=...) of a window showed, so click(window=, x, y) finds its pixels again."""

    pid: int
    rect: tuple[int, int, int, int]  # the window's, at that moment
    region: tuple[int, int, int, int]  # the part of the screen it shows: the window, cut off at the monitor's edge
    size: tuple[int, int]  # the picture's own pixels

    def fits(self, rect: tuple[int, int, int, int]) -> bool:
        """The window is still the size it was. (It may have moved.)"""
        old = self.rect
        return (rect[2] - rect[0], rect[3] - rect[1]) == (old[2] - old[0], old[3] - old[1])

    def point(self, x: int, y: int, rect: tuple[int, int, int, int]) -> tuple[int, int]:
        """The screen point in the middle of pixel x,y, with the window now at `rect`."""
        l, t, r, b = self.region
        return (l + rect[0] - self.rect[0] + int((x + 0.5) * (r - l) / self.size[0]),
                t + rect[1] - self.rect[1] + int((y + 0.5) * (b - t) / self.size[1]))


class Engine:
    def __init__(self, cfg) -> None:
        self.cfg = cfg
        self.activity = Activity()
        self.guard = Guard(cfg, self.activity)
        self.mouse = Mouse(self.guard)
        self.keyboard = Keyboard(self.guard)
        self.desk = Desk(self.guard, self.mouse)
        self.clipboard = Clipboard()
        self.events = EventMonitor(self.guard, self.desk, self.activity)
        self.inputmon = InputMonitor(self.guard, cfg.pause_hotkey)
        self.guard.listeners.append(self.inputmon.on_guard_event)
        self.overlay = (Overlay(self.guard, cfg.overlay, cfg.pause_hotkey, cfg.overlay_seconds)
                        if cfg.overlay != "off" else None)
        self.lock = ActionLock()
        self.cancelled = threading.Event()  # the client gave up on the call that is running
        self._watcher = None  # see watch()
        self.uia: UIA | None = None
        self.monitor_index = 0
        self.client_pids = win32.client_process_ids()
        self._seen_fg = 0  # window in front as last reported to the model
        self._seen_layout: list[tuple[int, tuple[int, int, int, int]]] | None = None  # front to back
        self._told = (0, 0.0)  # the newest event the model knows of, and when it was told
        self._followed = False  # the next step of a batch starts right after this one
        self._done_at = 0.0  # from when on the app has had its time (DONE) with the last input
        self._odd_shapes: set[int] = set()  # windows whose clickable shape isn't their rectangle
        self._pictures: dict[int, WindowPicture] = {}  # by window handle, oldest first
        self.viewer_url = ""
        self.transport_note = ""
        self.started = time.time()
        self._executor = concurrent.futures.ThreadPoolExecutor(max_workers=1, thread_name_prefix="ycu-worker")

    # ------------------------------------------------------------------ lifecycle
    def start(self) -> None:
        self._executor.submit(self._init_worker).result(timeout=60)
        self.events.start()
        self.inputmon.start()
        if self.overlay:
            self.overlay.start()
        self.events.ready.wait(5)
        log.info("agent bound to %s (%s); client processes protected: %s", self.guard.agent_name,
                 self.guard.agent_desktop, ", ".join(sorted(set(self.client_pids.values()))) or "none")

    def _init_worker(self) -> None:
        vdesktop.ensure_com()
        self.uia = UIA()

    def stop(self) -> None:
        for t in (self._watcher, self.events, self.inputmon, self.overlay):
            if t is not None:
                try:
                    t.stop()
                except Exception:
                    pass
        self._executor.shutdown(wait=False, cancel_futures=True)

    async def run(self, fn, *args, **kwargs):
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(self._executor, partial(fn, *args, **kwargs))

    def run_sync(self, fn, *args, **kwargs):
        """Run on the single desktop worker thread (COM MTA) and wait; serialises all desktop work."""
        return self._executor.submit(partial(self._in_turn, fn, *args, **kwargs)).result()

    def _in_turn(self, fn, *args, **kwargs):
        left = self._done_at - time.monotonic()
        if left > 0:  # sent together with the last action, so there was no thinking in between that gave the app time
            self.events.wait_quiet(left, 1.0)
            self._see()
        return fn(*args, **kwargs)

    # ------------------------------------------------------------------ helpers
    def view(self) -> View:
        mons = capture.monitors()
        mon = next((m for m in mons if m.index == self.monitor_index), None) or next(m for m in mons if m.primary)
        return capture.make_view(mon, self.cfg.max_width, self.cfg.max_height)

    def _to_screen(self, view: View, x: int, y: int) -> tuple[int, int]:
        if not (0 <= x < view.img_w and 0 <= y < view.img_h):
            raise ToolFailure(f"({x},{y}) is outside the screenshot (0..{view.img_w - 1}, 0..{view.img_h - 1}). "
                              "Coordinates are pixels of the latest full screenshot; for a spot in a window's own "
                              "picture, give click that window= too.")
        return view.to_screen(x, y)

    def _is_client_window(self, win: Win | None) -> bool:
        return bool(win and win.pid in self.client_pids)

    def _client_block(self, win: Win) -> Blocked:
        return Blocked(
            f"{win.label()} is the AI client itself (the chat/terminal this agent is driven from). The agent never "
            "types or clicks into it. Bring the target app to the front first (window_action focus, or click it).",
            "client_window",
        )

    # ------------------------------------------------------------------ stale-view protection
    def _remember(self) -> Win | None:
        """Record what the model is being told about the desktop: the window in front and the window layout.

        The user shares this desktop. If they (or a popup) rearrange it while the model is thinking, the next
        keystroke or pixel click would land in a window the model never looked at - their chat, for example. Such a
        call is refused once, with an explanation, instead of being carried out.
        """
        self._told = (self.events.last_seq, time.monotonic())
        return self._see()

    def _see(self) -> Win | None:
        if not self.guard.on_screen_now():
            return None
        fg = self.desk.foreground()
        self._seen_fg = fg.hwnd if fg else 0
        self._seen_layout = [(w.hwnd, win32.raw_window_rect(w.hwnd))
                             for w in self.desk.windows(include_shell=True, include_popups=True) if not w.minimized]
        return fg

    @staticmethod
    def _same_surface(now: int, want: int) -> bool:
        """The same window, an untitled menu/dropdown of the same app, or Start handing over to Search while typing."""
        if now == want:
            return True
        if not now or not want:
            return False
        a, b = win32.window_pid(now), win32.window_pid(want)
        if a != b:
            return win32.process_name(a).lower() in SEARCH_PROCESSES and win32.process_name(b).lower() in SEARCH_PROCESSES
        return not win32.window_text(now) or win32.class_name(now) in POPUP_CLASSES

    def _seen_at(self, sx: int, sy: int) -> int:
        """The window that was at this point when the model last looked (0 = the empty desktop)."""
        return next((h for h, (l, t, r, b) in self._seen_layout or [] if l <= sx < r and t <= sy < b), 0)

    def _check_fresh_point(self, sx: int, sy: int, hwnd: int, win: Win) -> None:
        if self._seen_layout is None:
            raise ToolFailure("Take a screenshot (or call get_ui) before using x,y: coordinates are pixels of that image.")
        bare_desktop = win32.class_name(hwnd) in ("Progman", "WorkerW")
        now = 0 if bare_desktop else hwnd
        if now in self._odd_shapes or self._same_surface(now, self._seen_at(sx, sy)):
            return
        self._remember()  # the refusal below tells the model what is there now, so repeating the call is fine
        if not self._same_surface(now, self._seen_at(sx, sy)):
            self._odd_shapes.add(now)  # rectangles can't judge this one; don't refuse it forever
        raise Blocked(
            f"The screen changed since your last look: that point is now on "
            f"{'the empty desktop' if bare_desktop else win.label()}. Nothing was clicked. Take a new screenshot or call "
            "get_ui; if this really is the right target, repeat the call.",
            "view_changed",
        )

    def _check_target_window(self, sx: int, sy: int, from_pixels: bool = False) -> Win | None:
        hwnd = self.desk.window_at(sx, sy)
        if not hwnd:
            return None
        if hwnd in OWN_HWNDS:
            return None
        win = self.desk._info(hwnd, self.desk.desktop_of(hwnd))
        if not self.desk.visible_to_agent(hwnd):
            raise Blocked(TASKBAR_OFF_LIMITS if win.shell and self.guard.on_screen_now() else
                          "That point is covered by a window that is not part of the agent desktop.", "foreign_window")
        if self._is_client_window(win):
            raise self._client_block(win)
        if win.shell:
            button = self.uia.element_at(sx, sy, hwnd)
            if button is not None:
                self._not_task_view(button)
        if from_pixels:
            self._check_fresh_point(sx, sy, hwnd, win)
        ensure_not_blocked_window(win)
        return win

    def _node_window_ok(self, node: Node) -> None:
        if node.top and not self.desk.visible_to_agent(node.top):
            raise ToolFailure(f"Element {node.id} belongs to a window that is no longer on the agent desktop.")
        self._not_task_view(node)

    @staticmethod
    def _not_task_view(node: Node) -> None:
        if node.aid == TASK_VIEW_BUTTON:
            raise Blocked("That is the Task View button. Task View shows and controls all of the user's desktops, so it is "
                          "off limits to the agent. Use list_windows and window_action(action='focus') to change windows.",
                          "task_view")

    def _element_point(self, node: Node) -> tuple[int, int]:
        self._node_window_ok(node)
        if node.top and win32.IsIconic(node.top):
            self._front(node.top)  # restore a minimized window first; its elements have no position until then
        rect = self.uia.live_rect(node)
        if (rect is None or self.uia.live_offscreen(node)) and self.uia.scroll_into_view(node):
            time.sleep(0.25)
            rect = self.uia.live_rect(node)
        point = self._center(node, rect)
        if node.top and not self._reaches(point, node.top):
            # Another window covers the element: bring its own window up and look again before touching anything.
            self._front(node.top)
            point = self._center(node, self.uia.live_rect(node))
            if not self._reaches(point, node.top):
                cover = self.desk.window_at(*point)
                raise ToolFailure(f"Element {node.id} ({node.short()}) is covered by "
                                  f"{self.desk._info(cover, None).label() if cover else 'another window'}; move or close "
                                  "that first. Nothing was clicked.")
        return point

    def _front(self, hwnd: int) -> None:
        win = self.desk._info(hwnd, self.desk.desktop_of(hwnd))
        if self._is_client_window(win):
            raise self._client_block(win)
        self.guard.checkpoint("input", "about to bring a window to the front")  # never pull the user off another desktop
        if not self.desk.in_front(hwnd):
            self.desk.focus(win)
            time.sleep(0.15)

    def _reaches(self, point: tuple[int, int], top: int) -> bool:
        at = self.desk.window_at(*point)
        return at in OWN_HWNDS or self._same_surface(at, top)

    @staticmethod
    def _center(node: Node, rect: tuple[int, int, int, int] | None) -> tuple[int, int]:
        if rect is None:
            raise ToolFailure(f"Element {node.id} ({node.short()}) has no on-screen position (hidden, collapsed or "
                              "scrolled away). Try element_action(scroll_into_view) or scroll first.")
        l, t, r, b = rect
        return (l + r) // 2, (t + b) // 2

    def _describe_point(self, sx: int, sy: int) -> str:
        node = self.uia.element_at(sx, sy, self.desk.window_at(sx, sy)) if self.uia else None
        if node is None:
            return ""
        return f" on [{node.id}] {node.short()}"

    def _parse_mods(self, modifiers: str) -> list[int]:
        out = []
        for tok in modifiers.replace(",", "+").split("+"):
            tok = tok.strip()
            if not tok:
                continue
            vk, _ = parse_key(tok)
            if vk not in MODIFIER_VKS:
                raise ToolFailure(f"{tok!r} is not a modifier (use ctrl, shift, alt, win)")
            out.append(vk)
        return out

    def _foreground_for_keys(self, target: int = 0) -> Win:
        """The window keystrokes will go to. `target` = the window of an element that was just focused on purpose."""
        fg = self.desk.foreground()
        if fg is None:
            raise Blocked("The window in front is not on the agent desktop, so keystrokes are not sent. Click or focus "
                          "a window on the agent desktop first.", "foreign_window")
        if self._is_client_window(fg):
            raise self._client_block(fg)
        if not self._same_surface(fg.hwnd, target) and not self._same_surface(fg.hwnd, self._seen_fg):
            first = self._seen_layout is None
            self._remember()  # the refusal below names this window, so repeating the call is fine
            raise Blocked(
                ("You haven't looked at the agent desktop yet; the window in front is "
                 if first else "The window in front changed since your last look (the user or another app switched); "
                               "it is now ")
                + f"{fg.label()}. Nothing was typed. If that is the right window, repeat the call; otherwise use "
                  "type_text(element=ID) or bring the right window to the front first.",
                "view_changed",
            )
        ensure_not_blocked_window(fg)
        return fg

    # ------------------------------------------------------------------ observation
    # How long an app gets to react to an action, in seconds without anything new. The model thinks for a second or
    # more before its next step, so it is told soon. What follows at once (the next step of a batch, a picture, a call
    # that was sent along) finds an app that had its time.
    SOON, DONE = 0.15, 0.38
    LATE = 10.0  # what happens this long after a report still counts as a slow reaction to that action

    def _late(self) -> list[dict]:
        """What happened after the model was last told, and soon enough to come from its last action."""
        seq, at = self._told
        return [e for e in self.events.since(seq) if e["kind"] != "user" and e["mono"] < at + self.LATE]

    def _obs_begin(self, window: int = 0) -> dict:
        fg = self.desk.foreground()
        seq = self.events.last_seq
        # Not the titles: the one in front is reported anyway, and some pages never stop changing theirs.
        late = [e for e in self._late() if e["seq"] <= seq and e["kind"] != "title_changed"]
        return {"late": late, "seq": seq, "mono": time.monotonic(), "window": window,
                "apps": {win32.window_pid(h) for h in (window, fg.hwnd if fg else 0) if h}}

    def _settle(self, obs: dict, point: tuple[int, int] | None, quiet: float, max_wait: float) -> bool:
        """Let the app react. False = it is still busy with the input after `max_wait` seconds.

        Many apps do the work of a click in the thread of their window and answer no messages until it is done, for
        example until the dialog they open shows. So a silent app is waited for, however slow it is.
        """
        end = time.monotonic() + max_wait
        fg = self.desk.foreground()
        spots = (fg.hwnd if fg else 0, self.desk.window_at(*point) if point else 0)
        apps = obs["apps"] | {win32.window_pid(h) for h in spots if h}
        self.events.wait_quiet(quiet, max_wait, apps)
        fg = self.desk.foreground()
        asked = fg.hwnd if fg else obs["window"]
        t = time.monotonic()
        if not asked or t >= end:
            return True
        if not win32.answers(asked, end - t):
            return False
        if time.monotonic() - t > 0.05:  # it was busy until now: what it did shows in the next moments
            self.events.wait_quiet(quiet, max(quiet, end - time.monotonic()), apps)
        return True

    def _obs_end(self, obs: dict, point: tuple[int, int] | None, quiet: float, max_wait: float) -> list[str]:
        ready = self._settle(obs, point, quiet, max_wait)
        evs = [e for e in self.events.since(obs["seq"]) if e["kind"] != "user"]
        lines: list[str] = []
        if obs["late"]:
            lines.append("Between your last call and this step:")
            lines += ["  " + ln for ln in EventMonitor.render(obs["late"], base=obs["mono"], limit=6)]
        if evs:
            lines.append("What changed:")
            lines += ["  " + ln for ln in EventMonitor.render(evs, base=obs["mono"], limit=12)]
        self._told = (evs[-1]["seq"] if evs else obs["seq"], time.monotonic())
        hidden = self.guard.hidden_by()
        if hidden:
            lines.append("Task View is open now; nothing can be done until it is closed." if hidden == "task_view" else
                         "The agent desktop is no longer on screen (the user switched desktops).")
            return lines
        fg = self._see()
        if fg:
            lines.append(f"In front: {fg.label()}")
            focus = self.uia.focused(fg.hwnd) if ready else None
            if focus is not None and (focus.role != "Window" or focus.name != fg.title):
                lines.append("Focus: " + Renderer(self.view(), None).line(focus, 0))
        if not ready:
            lines.append("The app is still busy with that and doesn't answer yet: wait_for what you expect to see.")
        elif not evs:
            lines.append("No window-level change detected (content inside the window may still have changed).")
        return lines

    def _action(self, kind: str, body, screenshot: bool = False, max_wait: float = 1.5, window: int = 0,
                patient: bool = False) -> Result:
        """Run an input action under the guard, the cross-process lock and the acting indicator.

        `window` = the one it is meant for, if that may not be the window in front. `patient` = don't report early.
        """
        quiet = self.DONE if patient or screenshot or self._followed else self.SOON
        self.guard.wait_clear(kind)
        with self.lock.hold(), self.guard.acting_scope(self._sentinel()):
            self.guard.check(kind)
            obs = self._obs_begin(window)
            text, point = body()
            self._done_at = time.monotonic() + self.DONE
            lines = [text] + self._obs_end(obs, point, quiet, max_wait)
        res = Result("\n".join(lines), point=point)
        if screenshot:
            shot = self.screenshot()
            res.images = shot.images
            res.text += "\n" + shot.text.splitlines()[0]
        return res

    def _sentinel(self) -> int:
        """A visible window that certainly lives on the agent desktop: the instant it leaves the screen, so has the user."""
        agent = self.guard.agent_desktop
        if agent is None:
            return 0
        mine = [w for w in self.desk.windows()
                if w.desktop == agent and not w.minimized and not win32.is_cloaked(w.hwnd)]
        # Store-app frames also get cloaked when their app closes, so prefer any other kind of window.
        mine.sort(key=lambda w: w.cls == "ApplicationFrameWindow")
        return mine[0].hwnd if mine else 0

    # ------------------------------------------------------------------ capture
    def grab_live(self, left: int, top: int, width: int, height: int):
        """The real screen, or None when the agent desktop is not (or no longer) the one being shown.

        Checked right before and right after the capture, and never during the desktop-switch animation, so a picture
        of the user's own desktop can't end up in a screenshot.
        """
        watch = self._sentinel()
        if not self.guard.refresh_desktop(watch):
            return None
        calm = self.guard.last_switch + 0.6 - time.monotonic()
        if calm > 0:
            time.sleep(calm)
            if not self.guard.refresh_desktop(watch):
                return None
        img = capture.grab_rect(left, top, width, height)
        return img if self.guard.refresh_desktop(watch) else None

    def capture_view(self, view: View, rect: tuple[int, int, int, int] | None = None):
        """(image, live): the real screen, or - while the user is elsewhere - a rebuild from the agent's own windows."""
        m = view.monitor
        l, t, r, b = rect or (m.left, m.top, m.left + m.width, m.top + m.height)
        img = self.grab_live(l, t, r - l, b - t)
        if img is not None:
            return img, True
        full = capture.composite(m, [w.hwnd for w in self.desk.windows() if not w.minimized])
        return full.crop((l - m.left, t - m.top, r - m.left, b - m.top)), False

    # ================================================================== perception
    def screenshot(self, monitor: int = 0, marks: bool = False, grid: bool = False, window: str = "") -> Result:
        if window:
            return self._window_shot(window, marks, grid)
        if monitor:
            if not any(m.index == monitor for m in capture.monitors()):
                raise ToolFailure(f"No monitor {monitor}. Monitors: {self._monitor_list()}")
            self.monitor_index = monitor
        view = self.view()
        fg = self._remember()
        img, active = self.capture_view(view)
        notes = []
        if not active:
            fg = None
            why = "Task View is open" if self.guard.hidden_by() == "task_view" else "the user is on another desktop"
            notes.append(f"NOTE: the agent desktop is not on screen ({why}). This image was rebuilt from the agent's own "
                         "windows and may be incomplete; mouse/keyboard actions are paused.")
        img = capture.scale_to_view(img, view)
        legend: list[str] = []
        if marks:
            labels: list[tuple[int, int, int, int]] = []
            frames: dict[int, tuple[int, int, int, int]] = {}
            nodes = self._mark_nodes(view, labels=labels, frames=frames)
            boxes, bounds = [], []
            r = Renderer(view, None)
            for n in nodes:
                boxes.append((n.id, view.rect_to_view(n.rect)))
                bounds.append(view.rect_to_view(frames[n.top]) if n.top in frames else None)
                legend.append(r.line(n, 0))
            capture.draw_marks(img, boxes, [view.rect_to_view(rc) for rc in labels], bounds)
        if grid:
            capture.draw_grid(img)
        if active:
            cx, cy = view.to_view(*win32.cursor_pos())
            capture.draw_cursor(img, cx, cy)
        data, mime = capture.encode(img, self.cfg.image_format)
        head = (f"Screenshot {view.img_w}x{view.img_h} ({view.describe()}). Click/scroll/drag coordinates are pixels "
                f"in this image.")
        lines = [head, "In front: " + (fg.label() if fg else "(none)") + " | " + self.guard.status_line()]
        lines += notes
        if legend:
            lines.append(f"Marked elements ({len(legend)}; use click(element=ID), drag(element=ID, ...) or "
                         "element_action):")
            lines += legend
        return Result("\n".join(lines), images=[(data, mime)])

    def _mark_nodes(self, view: View, limit: int = 220, labels: list | None = None,
                    frames: dict | None = None) -> list[Node]:
        """Clickable, actually-visible elements: menus first, then the window in front, the taskbar, others.

        When given, `labels` gets the screen rects of the text labels that show in those windows, and `frames` each
        window's rect by handle, so the number badges can keep off the labels and inside their own window."""
        fg = self.desk.foreground()
        popups = self.desk.popups_over(fg)
        quota: list[tuple[Win, int]] = [(p, 60) for p in popups]
        if fg:
            quota.append((fg, 150))
        tb = self.desk.taskbar()
        if tb:
            quota.append((tb, 40))
        for w in self.desk.windows():
            if len(quota) >= 7:
                break
            if w.minimized or any(q.hwnd == w.hwnd for q, _ in quota):
                continue
            if view.monitor.contains((w.rect[0] + w.rect[2]) // 2, (w.rect[1] + w.rect[3]) // 2):
                quota.append((w, 40))
        roots = {hwnd: root for hwnd, root, _ in self.uia.snapshot_many([w.hwnd for w, _ in quota], timeout=3.0)}
        out: list[Node] = []
        seen: set[int] = set()
        for w, budget in quota:
            root = roots.get(w.hwnd)
            if root is None:
                continue
            rend = Renderer(view, w.rect)
            if frames is not None:
                frames[w.hwnd] = w.rect
            for n in rend.labels(root) if labels is not None else []:
                c = n.center
                if len(labels) < 400 and c and view.monitor.contains(*c) and self.desk.window_at(*c) == w.hwnd:
                    labels.append(n.rect)
            taken = 0
            for n in rend.markable(root):
                c = n.center
                if not c or not view.monitor.contains(*c) or n.id in seen:
                    continue
                if self.desk.window_at(*c) != w.hwnd:  # covered by another window: not clickable right now
                    continue
                seen.add(n.id)
                out.append(n)
                taken += 1
                if taken >= budget or len(out) >= limit:
                    break
            if len(out) >= limit:
                break
        return out

    def _window_shot(self, window: str, marks: bool, grid: bool) -> Result:
        """A closer look at one window: just that window, at up to its real size, even where other windows cover it
        or while the agent desktop is not on screen. click(window=, x, y) takes its pixels (see _picture_point); x,y for
        the other actions keep meaning the full screenshot."""
        win = self.desk.resolve(window)
        if win.minimized:
            raise ToolFailure(f"{win.label()} is minimized; restore it first (window_action restore).")
        view = self.view()
        mon = view.monitor
        l, t, r, b = win.rect
        region = (max(l, mon.left), max(t, mon.top), min(r, mon.left + mon.width), min(b, mon.top + mon.height))
        if region[2] <= region[0] or region[3] <= region[1]:
            raise ToolFailure(f"{win.label()} is not on the monitor being viewed; switch with screenshot(monitor=N) or "
                              "move the window.")
        fg = self._remember()
        img, notes = self._window_image(win, region, kind="picture")
        if img is None:
            img, live = self.capture_view(view, region)
            if not live:
                notes.append("NOTE: the agent desktop is not on screen; this picture was rebuilt from its windows and "
                             "may be incomplete.")
        rw, rh = region[2] - region[0], region[3] - region[1]
        scale = min(1.0, self.cfg.max_width / rw, self.cfg.max_height / rh)
        if scale < 1.0:
            img = img.resize((max(1, round(rw * scale)), max(1, round(rh * scale))), capture.Image.LANCZOS)
        legend: list[str] = []
        if marks:
            r = Renderer(view, win.rect)
            boxes = []
            try:
                root = self.uia.snapshot(win.hwnd)
            except ToolFailure:
                root = None
                notes.append("Nothing is marked: this window is not answering UI Automation right now.")

            def shown(rect) -> bool:
                return rect[2] > region[0] and rect[3] > region[1] and rect[0] < region[2] and rect[1] < region[3]

            def in_picture(rect) -> tuple[int, int, int, int]:
                nl, nt, nr, nb = rect
                return tuple(round((v - o) * scale) for v, o in
                             ((max(nl, region[0]), region[0]), (max(nt, region[1]), region[1]),
                              (min(nr, region[2]), region[0]), (min(nb, region[3]), region[1])))

            for n in r.markable(root) if root is not None else []:
                if not shown(n.rect):
                    continue  # outside the picture
                boxes.append((n.id, in_picture(n.rect)))
                legend.append(r.line(n, 0, pos=False))  # full-screenshot pixels would not match this picture
                if len(boxes) >= 150:
                    break
            labels = [in_picture(n.rect) for n in r.labels(root) if shown(n.rect)] if root is not None else []
            capture.draw_marks(img, boxes, labels)
        if grid:
            capture.draw_grid(img)
        self._pictures.pop(win.hwnd, None)
        self._pictures[win.hwnd] = WindowPicture(win.pid, win.rect, region, img.size)
        while len(self._pictures) > 20:
            self._pictures.pop(next(iter(self._pictures)))
        data, mime = capture.encode(img, self.cfg.image_format)
        (vl, vt), (vr, vb) = view.to_view(region[0], region[1]), view.to_view(region[2], region[3])
        size = "its real size" if scale >= 1.0 else f"x{scale:.2f} of its real size"
        lines = [f"Picture of {win.label()} alone, {img.width}x{img.height} ({size}). Click a spot in it with "
                 f'click(window="#{win.hwnd}", x=, y=) in this picture\'s pixels, or act by element id (marks=true) or '
                 "click(name=...). x,y for scroll, drag and move_mouse mean the full screenshot, where this window "
                 f"spans {vl},{vt} to {vr},{vb}.",
                 "In front: " + (fg.label() if fg else "(none)") + " | " + self.guard.status_line()]
        lines += notes
        if legend:
            lines.append(f"Marked elements ({len(legend)}; use click(element=ID), drag(element=ID, ...) or "
                         "element_action):")
            lines += legend
        return Result("\n".join(lines), images=[(data, mime)])

    def zoom(self, x: int, y: int, width: int, height: int) -> Result:
        view = self.view()
        if width <= 0 or height <= 0:
            raise ToolFailure("width and height must be positive")
        x2, y2 = min(view.img_w - 1, x + width), min(view.img_h - 1, y + height)
        sx1, sy1 = self._to_screen(view, max(0, x), max(0, y))
        sx2, sy2 = view.to_screen(x2, y2)
        w, h = max(1, sx2 - sx1), max(1, sy2 - sy1)
        img, _live = self.capture_view(view, (sx1, sy1, sx1 + w, sy1 + h))
        factor = 1.0
        longest = max(img.width, img.height)
        if longest < 800:
            factor = min(4.0, 800 / longest)
        elif img.width > 1568 or img.height > 1568:
            factor = 1568 / longest
        if abs(factor - 1.0) > 0.01:
            img = img.resize((max(1, int(img.width * factor)), max(1, int(img.height * factor))),
                             capture.Image.LANCZOS)
        data, mime = capture.encode(img, "png")
        return Result(
            f"Zoomed view region x={x} y={y} w={width} h={height} (screen {sx1},{sy1} {w}x{h}) shown at {factor:.2f}x "
            f"of real pixels. Action coordinates still refer to the full screenshot, not this zoomed image.",
            images=[(data, mime)],
        )

    def get_ui(self, window: str = "", mode: str = "interactive", query: str = "", max_items: int = 200) -> Result:
        mode = mode.lower().strip() or "interactive"
        if mode not in ("interactive", "all", "text"):
            raise ToolFailure("mode must be interactive, all or text")
        win = self.desk.resolve(window)
        view = self.view()
        root = self.uia.snapshot(win.hwnd)
        renderer = Renderer(view, win.rect if not win.minimized else None)
        state = []
        if win.minimized:
            state.append("minimized - restore it to interact")
        if win.maximized:
            state.append("maximized")
        fgw = self._remember()
        if fgw and fgw.hwnd == win.hwnd:
            state.append("in front")
        l, t, r, b = win.rect
        vl, vt = view.to_view(l, t)
        head = (f"Window {win.label()}{(' [' + ', '.join(state) + ']') if state else ''} at {vl},{vt} size "
                f"{int((r - l) * view.scale)}x{int((b - t) * view.scale)} (view px)")
        lines = [head]
        if query:
            found = renderer.matches(root, query, "", max_items)
            lines.append(f"Elements matching {query!r}: {len(found)}")
            lines += [renderer.line(n, 1) for n in found]
        else:
            body, gone, over = renderer.tree(root, mode, max_items)
            hint = "" if mode == "all" else "mode='all', "
            lines += body or [f"  (no accessible elements; try {hint}read_text (OCR) or a screenshot)"]
            lines += renderer.hidden_lines(gone, over, max_items)
        if not window:
            for p in self.desk.popups_over(win if fgw and fgw.hwnd == win.hwnd else None):
                try:
                    proot = self.uia.snapshot(p.hwnd, max_nodes=1500, timeout=3.0)
                except ToolFailure:
                    continue
                pbody, _, _ = Renderer(view, p.rect).tree(proot, mode, 80)
                if pbody:
                    lines.append(f"Open popup/menu {p.label()}:")
                    lines += pbody
        if not self.guard.on_screen_now():
            lines.append("NOTE: the agent desktop is not on screen; positions are where elements will be once it is.")
        return Result("\n".join(lines))

    def find(self, text: str, role: str = "", window: str = "", max_results: int = 20) -> Result:
        if not text and not role:
            raise ToolFailure("give text and/or role to search for")
        view = self.view()
        if window:
            wins = [self.desk.resolve(window)]
        else:
            fg = self.desk.foreground()
            wins = self.desk.popups_over(fg) + ([fg] if fg else [])
            for w in self.desk.windows():
                if len(wins) >= 8:
                    break
                if not any(x.hwnd == w.hwnd for x in wins):
                    wins.append(w)
            tb = self.desk.taskbar()
            if tb:
                wins.append(tb)
        lines: list[str] = []
        skipped: list[str] = []
        total = 0
        by_hwnd = {w.hwnd: w for w in wins}
        timeout = 8.0 if window else 3.5
        for hwnd, root, err in self.uia.snapshot_many([w.hwnd for w in wins], timeout=timeout):
            w = by_hwnd[hwnd]
            if root is None:
                skipped.append(w.label())
                continue
            if total >= max_results:
                continue
            found = Renderer(view, None).matches(root, text, role, max_results - total)
            if found:
                lines.append(f"In {w.label()}:")
                lines += [Renderer(view, None).line(n, 1) for n in found]
                total += len(found)
        note = (f"\n(Not searched - not answering UI Automation: {', '.join(skipped)}. Try read_text/screenshot.)"
                if skipped else "")
        if not lines:
            spots: list[Spot] = []
            if text and not role:  # maybe the app draws that text itself: look for it on the screen
                fg = self.desk.foreground()
                look = wins[:1] if window else (self.desk.popups_over(fg) + [fg] if fg else [])
                spots = self._text_spots(look, text, own_image=True)
            if spots:
                out = [f"No element matching {text!r}, but that text is drawn in {len(spots)} place(s) (read off the "
                       "screen, so no element ids):"]
                for s in spots[:max_results]:
                    vx, vy = view.to_view(*s.point)
                    whole = "" if s.line == s.text else f" (in the line {json.dumps(s.line, ensure_ascii=False)})"
                    out.append(f"  In {s.win.label()}: {json.dumps(s.text, ensure_ascii=False)} @{vx},{vy}{whole}")
                out.append("Click it with click(name=...) while its window is in front, or with click(x, y).")
                return Result("\n".join(out) + note)
            return Result(f"No element matching text={text!r} role={role!r} in {len(wins) - len(skipped)} window(s) "
                          f"on the agent desktop.{note}")
        return Result(f"{total} match(es):\n" + "\n".join(lines) + note)

    def read_text(self, x: int = -1, y: int = -1, width: int = -1, height: int = -1, window: str = "") -> Result:
        if not ocr.available():
            raise ToolFailure("Windows OCR is not available on this PC (no OCR language installed).")
        view = self.view()
        mon = view.monitor
        img, notes = None, []
        if window:
            win = self.desk.resolve(window)
            if win.minimized:
                raise ToolFailure(f"{win.label()} is minimized; restore it first (window_action restore).")
            l, t, r, b = win.rect
            region = (max(l, mon.left), max(t, mon.top), min(r, mon.left + mon.width), min(b, mon.top + mon.height))
            if region[2] <= region[0] or region[3] <= region[1]:
                raise ToolFailure(f"{win.label()} is not on the monitor being viewed; switch with "
                                  "screenshot(monitor=N) or move the window.")
            img, notes = self._window_image(win, region)
        elif width > 0 and height > 0:
            sx1, sy1 = self._to_screen(view, max(0, x), max(0, y))
            sx2, sy2 = view.to_screen(min(view.img_w, x + width), min(view.img_h, y + height))
            region = (sx1, sy1, sx2, sy2)
        else:
            region = (mon.left, mon.top, mon.left + mon.width, mon.top + mon.height)
        rw, rh = region[2] - region[0], region[3] - region[1]
        if rw <= 0 or rh <= 0:
            raise ToolFailure("empty region")
        if img is None:
            img, active = self.capture_view(view, region)
            if not active:
                notes.append("NOTE: agent desktop not on screen; text came from a rebuilt image of its windows.")
        lines = ocr.recognize(img)
        lines.sort(key=lambda it: (round(it[1][1] / 8), it[1][0]))
        out = [f"OCR text ({len(lines)} lines), positions are view coordinates of each line's center:"]
        for text, (lx, ly, lw, lh) in lines:
            vx, vy = view.to_view(region[0] + lx + lw / 2, region[1] + ly + lh / 2)
            out.append(f"  {json.dumps(text, ensure_ascii=False)} @{vx},{vy}")
        return Result("\n".join(out + notes))

    def _covering(self, win: Win, region: tuple[int, int, int, int], grid: int = 12) -> list[int]:
        """Other windows that are on top of part of `region` of `win` right now (checked on a grid of points)."""
        l, t, r, b = region
        verdict: dict[int, bool] = {}
        found: list[int] = []
        for gy in range(grid):
            for gx in range(grid):
                at = self.desk.window_at(l + (r - l) * (2 * gx + 1) // (2 * grid),
                                         t + (b - t) * (2 * gy + 1) // (2 * grid))
                if at not in verdict:  # our own overlay never shows in captures; menus of the same app belong to it
                    verdict[at] = not at or at in OWN_HWNDS or self._same_surface(at, win.hwnd)
                if not verdict[at] and at not in found:
                    found.append(at)
        return found

    def _window_image(self, win: Win, region: tuple[int, int, int, int], kind: str = "text"):
        """(image of `region` showing only `win`, notes), or (None, notes) when the screen itself is the right picture.

        On screen and uncovered, the screen is the most faithful picture. When other windows cover part of it, or the
        agent desktop isn't shown, the window draws itself into an image of its own, so their text isn't read.
        `kind` words the notes: "text" (read_text, find) or "picture" (screenshot of a window).
        """
        on_screen = self.guard.on_screen_now()
        covering = self._covering(win, region) if on_screen else []
        if on_screen and not covering:
            return None, []
        got = capture.print_window(win.hwnd)
        if got is not None and not capture.is_blank(got[0]):
            img, (gl, gt, _gr, _gb) = got
            img = img.crop((region[0] - gl, region[1] - gt, region[2] - gl, region[3] - gt))
            if kind == "picture":
                return img, ["NOTE: other windows cover part of this window; this picture is the window's own image "
                             "of itself, not the screen." if covering else
                             "NOTE: the agent desktop is not on screen; this picture is the window's own image of itself."]
            return img, ["NOTE: other windows cover part of this window, so the text was read from an image of the "
                         "window itself, not from the screen." if covering else
                         "NOTE: agent desktop not on screen; text came from an image of this window."]
        if not on_screen:
            return None, []  # capture_view rebuilds the desktop from its windows
        names = ", ".join(self.desk._info(h, self.desk.desktop_of(h)).label() for h in covering[:3])
        if kind == "picture":
            return None, [f"WARNING: {names} covers part of this window and this window can't draw itself into an "
                          "image, so the covered part shows the window on top. Bring this window to the front first "
                          "(window_action focus) for a clean picture."]
        return None, [f"WARNING: {names} covers part of this window and this window can't draw itself into an "
                      "image, so text from the covered part belongs to the window on top. Bring this window to the "
                      "front first (window_action focus) for a clean read."]

    def _text_spots(self, wins: list[Win], query: str, own_image: bool) -> list[Spot]:
        """Where `query` is written in these windows, read with OCR. Whole-word matches win over partial ones.

        own_image=False (to click): the screen as it is, and only where that window really is on top.
        own_image=True (to find): the window's own image where others cover it or the agent desktop is away.
        """
        if not query.strip() or not ocr.available():
            return []
        view = self.view()
        mon = view.monitor
        spots: list[Spot] = []
        for win in wins:
            if win.minimized:
                continue
            l, t, r, b = win.rect
            region = (max(l, mon.left), max(t, mon.top), min(r, mon.left + mon.width), min(b, mon.top + mon.height))
            if region[2] <= region[0] or region[3] <= region[1]:
                continue
            if own_image:
                img, _notes = self._window_image(win, region)
                if img is None:
                    img, _live = self.capture_view(view, region)
            else:
                img = self.grab_live(region[0], region[1], region[2] - region[0], region[3] - region[1])
                if img is None:
                    return []  # the agent desktop left the screen
            for hit in ocr.find_text(ocr.recognize_words(img), query):
                x, y, w, h = hit.box
                box = (region[0] + int(x), region[1] + int(y), region[0] + int(x + w + 0.999),
                       region[1] + int(y + h + 0.999))
                spot = Spot(hit.text, hit.line, hit.exact, box, win)
                if not own_image and not self._reaches(spot.point, win.hwnd):
                    continue  # another window is on top of it there
                px, py = spot.point
                if any(s.text == spot.text and abs(s.point[0] - px) <= 6 and abs(s.point[1] - py) <= 6 for s in spots):
                    continue  # a menu shows in its own image and in that of the window under it: one place
                spots.append(spot)
        exact = [s for s in spots if s.exact]
        return exact or spots

    def list_windows(self) -> Result:
        view = self.view()
        wins = self.desk.windows()
        fg = self._remember()
        lines = [self.guard.status_line(), f"Monitors: {self._monitor_list()}; {view.describe()}",
                 f"Windows on the agent desktop ({len(wins)}, front to back):"]
        for w in wins:
            l, t, r, b = w.rect
            flags = []
            if fg and w.hwnd == fg.hwnd:
                flags.append("IN FRONT")
            if w.minimized:
                flags.append("minimized")
            if w.maximized:
                flags.append("maximized")
            if self._is_client_window(w):
                flags.append("AI client - off limits")
            if w.desktop is None:
                flags.append("shared/pinned")
            pos = "" if w.minimized else f" at {view.to_view(l, t)[0]},{view.to_view(l, t)[1]} size {int((r - l) * view.scale)}x{int((b - t) * view.scale)}"
            lines.append(f"  {w.label()}{pos}{(' [' + ', '.join(flags) + ']') if flags else ''}")
        if not wins:
            lines.append("  (none)")
        return Result("\n".join(lines))

    def _monitor_list(self) -> str:
        return ", ".join(f"{m.index}: {m.width}x{m.height}{' primary' if m.primary else ''}" for m in capture.monitors())

    # ================================================================== actions
    def click(self, x: int = -1, y: int = -1, element: int = 0, name: str = "", button: str = "left",
              clicks: int = 1, modifiers: str = "", screenshot: bool = False, window: str = "") -> Result:
        mods = self._parse_mods(modifiers)

        def body():
            view = self.view()
            what = spot = ""
            by_look = False  # the point comes from what the model saw: refuse it if something else is there now
            if element:
                node = self.uia.get(element)
                sx, sy = self._element_point(node)
                what = f"[{node.id}] {node.short()}"
            elif name:
                (sx, sy), what = self._name_target(name, window)
            elif x >= 0 and y >= 0 and window:
                (sx, sy), win, by_look = self._picture_point(window, x, y)
                spot = f" ({x},{y} in the picture of {win.label()})"
            elif x >= 0 and y >= 0:
                sx, sy = self._to_screen(view, x, y)
                by_look = True
            else:
                raise ToolFailure("give x and y (screenshot pixels; with window=, pixels of that window's picture), "
                                  "element (id) or name")
            self._check_target_window(sx, sy, from_pixels=by_look)
            if not what:
                what = self._describe_point(sx, sy).strip()
                what = what[3:] if what.startswith("on ") else what
            self.mouse.click(sx, sy, button, max(1, min(3, clicks)), mods)
            vx, vy = view.to_view(sx, sy)
            label = {1: "Clicked", 2: "Double-clicked", 3: "Triple-clicked"}.get(max(1, min(3, clicks)), "Clicked")
            btn = "" if button == "left" else f" ({button} button)"
            mod = f" with {modifiers}" if modifiers else ""
            return f"{label}{btn}{mod} at {vx},{vy}{spot}" + (f" on {what}" if what else ""), (sx, sy)

        return self._action("input", body, screenshot)

    def _picture_point(self, window: str, x: int, y: int) -> tuple[tuple[int, int], Win, bool]:
        """Where pixel x,y of the picture screenshot(window=...) gave of a window is on the screen now: (point, window,
        whether the last look tells which of its menus was there).

        The window may have moved since. It comes to the front first if it is minimized or covered at that spot.
        """
        win = self.desk.resolve(window)
        pic = self._pictures.get(win.hwnd)
        if pic is None or pic.pid != win.pid:
            raise ToolFailure("With window=, x,y are pixels of that window's own picture, and there is none yet: call "
                              f'screenshot(window="#{win.hwnd}") first. Nothing was clicked.')
        raised = win.minimized
        if raised:
            self._front(win.hwnd)
            win = self.desk.resolve(f"#{win.hwnd}")
        if not pic.fits(win.rect):
            raise ToolFailure(f"{win.label()} has changed size since that picture, so its pixels don't match any more. "
                              f'Take a new one with screenshot(window="#{win.hwnd}"). Nothing was clicked.')
        w, h = pic.size
        if not (0 <= x < w and 0 <= y < h):
            raise ToolFailure(f"({x},{y}) is outside the picture of {win.label()} (0..{w - 1}, 0..{h - 1}). With "
                              "window=, x,y are pixels of that picture, not of the full screenshot. Nothing was clicked.")
        point = pic.point(x, y, win.rect)
        if not self._reaches(point, win.hwnd):
            self._front(win.hwnd)
            raised = True
            if not self._reaches(point, win.hwnd):
                cover = self.desk.window_at(*point)
                by = self.desk._info(cover, None).label() if cover else "something else, or off the screen"
                raise ToolFailure(f"That spot of {win.label()} is covered by {by}; move or close that first. Nothing "
                                  "was clicked.")
        seen = self._seen_at(*point)
        return point, win, not raised and win.rect == pic.rect and bool(seen) and win32.window_pid(seen) == win.pid

    def _name_target(self, name: str, window: str = "") -> tuple[tuple[int, int], str]:
        """(screen point, what it is) for click(name=): a control of that name in the window in front, its open menus
        or the taskbar; failing that, that text where the window in front shows it (OCR). Apps that draw their own
        controls - games, canvases, many custom UIs - have no control to find, only text on the screen.

        With `window`, only there; it comes to the front first."""
        if window:
            fg = self.desk.resolve(window)
            now = self.desk.foreground()
            if not fg.shell and (fg.minimized or now is None or now.hwnd != fg.hwnd):
                self._front(fg.hwnd)
                fg = self.desk.resolve(f"#{fg.hwnd}")
        else:
            fg = self.desk.foreground()
        if fg is None:
            raise ToolFailure("No window in front on the agent desktop to search; use element ids from get_ui/find.")
        front = self.desk.popups_over(fg) + [fg]
        wins = list(front)
        tb = None if window else self.desk.taskbar()
        if tb:
            wins.append(tb)
        low = name.lower().strip()
        candidates: list[Node] = []
        view = self.view()
        by_hwnd = {w.hwnd: w for w in wins}
        silent: list[str] = []
        for hwnd, root, _err in self.uia.snapshot_many(list(by_hwnd), timeout=5.0):
            if root is not None:
                candidates += Renderer(view, by_hwnd[hwnd].rect).actionable(root)
            else:
                silent.append(by_hwnd[hwnd].label())
        exact = [n for n in candidates if n.name.lower() == low]
        partial = [n for n in candidates if low in n.name.lower()]
        pick = exact or partial
        if len(pick) > 1:
            opts = "; ".join(f"[{n.id}] {n.short()}" for n in pick[:6])
            raise ToolFailure(f"{len(pick)} elements match {name!r}: {opts}. Use click(element=ID).")
        if pick:
            return self._element_point(pick[0]), f"[{pick[0].id}] {pick[0].short()}"
        spots = self._text_spots(front, name, own_image=False)
        if len(spots) == 1:
            return spots[0].point, (f"the text {json.dumps(spots[0].text, ensure_ascii=False)} (read off the screen: "
                                    "no control has that name)")
        if spots:
            where = "; ".join(f"{json.dumps(s.text, ensure_ascii=False)} @{vx},{vy}"
                              for s in spots[:6] for vx, vy in [view.to_view(*s.point)])
            raise ToolFailure(f"No control is named {name!r}, and that text shows in {len(spots)} places: {where}. "
                              "Give more of the text, or click(x, y) the right one. Nothing was clicked.")
        if silent:
            raise ToolFailure(f"Couldn't look for {name!r}: {', '.join(silent)} is not answering UI Automation (busy, or "
                              "waiting for a dialog). Take a screenshot and click by x,y, or use press_keys (enter / esc).")
        raise ToolFailure(f"No control named {name!r} in the window in front, and no such text shows in it. Use get_ui "
                          "or find, or take a screenshot.")

    def type_text(self, text: str, element: int = 0, clear: bool = False, enter: bool = False,
                  screenshot: bool = False) -> Result:
        def body():
            point = None
            target = 0
            if element:
                node = self.uia.get(element)
                self._node_window_ok(node)
                target = node.top
                if target:
                    self._front(target)
                try:
                    self.uia.focus(node)
                    focused = self.uia.has_focus(node)
                except ToolFailure:
                    focused = False
                if not focused:  # the control ignored the focus request: click it like a person would
                    sx, sy = self._element_point(node)
                    self._check_target_window(sx, sy)
                    self.mouse.click(sx, sy)
                    point = (sx, sy)
                time.sleep(0.08)
                now = self.desk.foreground()
                if target and not (now and self._same_surface(now.hwnd, target)):
                    raise ToolFailure(f"Couldn't bring the window of element {node.id} to the front, so nothing was "
                                      "typed (keystrokes always go to the window in front). Click the window first.")
            fg = self._foreground_for_keys(target)

            def same_window() -> bool:
                front = win32.h(win32.GetForegroundWindow())
                return self._same_surface(win32.h(win32.GetAncestor(front, win32.GA_ROOT)) or front, fg.hwnd)

            if clear:
                self.keyboard.press_sequence("ctrl+a, delete", same_window=same_window)
            n = self.keyboard.type_text(text, same_window)
            if enter:
                self.keyboard.press_sequence("enter", same_window=same_window)
            preview = text if len(text) <= 60 else text[:57] + "..."
            return (f"Typed {n} characters into {fg.label()}: {json.dumps(preview, ensure_ascii=False)}"
                    + (" + Enter" if enter else "")), point

        return self._action("input", body, screenshot)

    def press_keys(self, keys: str, repeat: int = 1, screenshot: bool = False) -> Result:
        combos = parse_sequence(keys)  # validate early

        def body():
            global_combo = all(any(vk in (0x5B, 0x5C) for vk in c) for c in combos)
            fg = self.desk.foreground()
            if not global_combo:
                fg = self._foreground_for_keys()
            n = self.keyboard.press_sequence(keys, max(1, min(50, repeat)))
            where = f" in {fg.label()}" if fg else ""
            return f"Pressed {keys}" + (f" x{repeat}" if repeat > 1 else "") + where + f" ({n} key events)", None

        windows_key = any(vk in (0x5B, 0x5C) for c in combos for vk in c)  # Start, Run...: another process reacts
        return self._action("input", body, screenshot, patient=windows_key)

    def scroll(self, direction: str = "down", amount: int = 3, x: int = -1, y: int = -1, element: int = 0,
               screenshot: bool = False) -> Result:
        direction = direction.lower().strip()
        if direction not in ("up", "down", "left", "right"):
            raise ToolFailure("direction must be up, down, left or right")
        amount = max(1, min(50, amount))

        def body():
            view = self.view()
            if element:
                sx, sy = self._element_point(self.uia.get(element))
            elif x >= 0 and y >= 0:
                sx, sy = self._to_screen(view, x, y)
            else:
                fg = self.desk.foreground()
                if fg is None or fg.minimized:
                    raise ToolFailure("No window in front; give x,y or element to scroll.")
                l, t, r, b = fg.rect
                sx, sy = (l + r) // 2, (t + b) // 2
            win = self._check_target_window(sx, sy, from_pixels=not element and x >= 0 and y >= 0)
            dy = amount if direction == "down" else -amount if direction == "up" else 0
            dx = amount if direction == "right" else -amount if direction == "left" else 0
            self.mouse.scroll(sx, sy, dx, dy)
            vx, vy = view.to_view(sx, sy)
            return f"Scrolled {direction} {amount} notch(es) at {vx},{vy}" + (f" in {win.label()}" if win else ""), (sx, sy)

        return self._action("input", body, screenshot)

    def drag(self, x1: int = -1, y1: int = -1, x2: int = -1, y2: int = -1, button: str = "left",
             duration: float = 0.5, screenshot: bool = False, element: int = 0, to_element: int = 0) -> Result:
        def body():
            view = self.view()

            def end(x: int, y: int, el: int, which: str) -> tuple[tuple[int, int], str, Node | None]:
                if el:
                    node = self.uia.get(el)
                    return self._element_point(node), f"[{node.id}] {node.short()}", node
                if x >= 0 and y >= 0:
                    return self._to_screen(view, x, y), f"{x},{y}", None
                raise ToolFailure(f"give the drag's {which}: " + ("element or x1,y1" if which == "start" else
                                                                   "to_element or x2,y2"))

            a, what_a, node_a = end(x1, y1, element, "start")
            b, what_b, _node_b = end(x2, y2, to_element, "end")
            if node_a is not None and node_a.top and not self._reaches(a, node_a.top):
                # bringing the drop target's window up covered the start
                raise ToolFailure("The windows of the drag's start and end overlap there; move them apart "
                                  "(window_action move) so both show, then drag again. Nothing was dragged.")
            self._check_target_window(*a, from_pixels=not element)
            self._check_target_window(*b, from_pixels=not to_element)
            self.mouse.drag(a[0], a[1], b[0], b[1], button, max(0.1, min(5.0, duration)))
            return f"Dragged from {what_a} to {what_b}", b

        return self._action("input", body, screenshot)

    def move_mouse(self, x: int = -1, y: int = -1, element: int = 0) -> Result:
        def body():
            view = self.view()
            if element:
                sx, sy = self._element_point(self.uia.get(element))
            elif x >= 0 and y >= 0:
                sx, sy = self._to_screen(view, x, y)
            else:
                raise ToolFailure("give x,y or element")
            self._check_target_window(sx, sy, from_pixels=not element)
            self.mouse.glide(sx, sy, duration=0.15, steps=8)
            vx, vy = view.to_view(sx, sy)
            return f"Mouse moved to {vx},{vy}{self._describe_point(sx, sy)}", (sx, sy)

        return self._action("input", body, max_wait=0.8)

    def element_action(self, element: int, action: str, value: str = "", screenshot: bool = False) -> Result:
        action = action.lower().strip()
        node = self.uia.get(element)
        self._node_window_ok(node)
        if action == "read":
            text = self.uia.read_text(node)
            return Result(f"Text of [{node.id}] {node.short()} ({len(text)} chars):\n{text}")
        if action == "get_ui":
            view = self.view()
            body, gone, over = Renderer(view, None).tree(self._refresh_subtree(node), "all", 200)
            body = body or ["  (nothing inside it is exposed to UI Automation. Text or pictures the app draws itself "
                            "are not in this tree: read them with read_text(window=...) or look with zoom.)"]
            return Result("\n".join([f"Subtree of [{node.id}] {node.short()}:"] + body
                                    + Renderer.hidden_lines(gone, over, 200)))
        def scroll_into_view() -> str:
            if not self.uia.scroll_into_view(node):
                raise ToolFailure("This element can't scroll itself into view; use the scroll tool instead.")
            return "scrolled into view"

        def amount() -> int:
            try:
                return max(1, min(50, int(value or 3)))
            except ValueError as e:
                raise ToolFailure("value must be a number of scroll steps") from e

        handlers = {
            "invoke": lambda: self.uia.invoke(node),
            "toggle": lambda: self.uia.toggle(node),
            "select": lambda: self.uia.select(node),
            "expand": lambda: self.uia.expand(node, True),
            "collapse": lambda: self.uia.expand(node, False),
            "focus": lambda: self.uia.focus(node),
            "set_value": lambda: self.uia.set_value(node, value),
            "scroll_into_view": scroll_into_view,
            "scroll_up": lambda: self.uia.scroll(node, "up", amount()),
            "scroll_down": lambda: self.uia.scroll(node, "down", amount()),
        }
        if action not in handlers:
            raise ToolFailure("action must be one of: invoke, toggle, select, expand, collapse, focus, set_value, "
                              "scroll_into_view, scroll_up, scroll_down, read, get_ui")
        if node.top:
            win = self.desk._info(node.top, self.desk.desktop_of(node.top))
            if self._is_client_window(win):
                raise self._client_block(win)

        def body():
            outcome = handlers[action]()
            shown = "••••" if node.password and action == "set_value" else json.dumps(value[:60], ensure_ascii=False)
            extra = f" = {shown}" if action == "set_value" else ""
            return f"{action} on [{node.id}] {node.short()}{extra}: {outcome}", None

        return self._action("pattern", body, screenshot, window=node.top)

    def _refresh_subtree(self, node: Node) -> Node:
        try:
            cached = node.el.BuildUpdatedCache(self.uia.cr_tree)
        except Exception as e:
            raise ToolFailure(f"Element {node.id} is gone; call get_ui again.") from e
        return self.uia._build(cached, node.top, [2000])

    def window_action(self, window: str, action: str, x: int = -1, y: int = -1, width: int = -1,
                      height: int = -1) -> Result:
        win = self.desk.resolve(window)
        if self._is_client_window(win) and action.lower() not in ("minimize",):
            raise self._client_block(win)

        def body():
            rect = None
            if action.lower() in ("move", "resize"):
                view = self.view()
                if x < 0 or y < 0:
                    raise ToolFailure("move/resize need x and y (view pixels)")
                sx, sy = view.to_screen(x, y)
                if action.lower() == "resize":
                    if width <= 0 or height <= 0:
                        raise ToolFailure("resize needs width and height (view pixels)")
                    rect = (sx, sy, int(width / view.scale), int(height / view.scale))
                else:
                    rect = (sx, sy, 0, 0)
            return self.desk.window_action(win, action, rect), None

        return self._action("input", body)

    def launch(self, target: str, arguments: str = "", wait: float = 10.0) -> Result:
        def body():
            before = {w.hwnd for w in self.desk.windows()}
            started = self.desk.launch(target, arguments)
            deadline = time.monotonic() + max(0.0, min(60.0, wait))
            new: Win | None = None
            while time.monotonic() < deadline:
                time.sleep(0.25)
                fresh = [w for w in self.desk.windows() if w.hwnd not in before and not self._is_client_window(w)]
                if fresh:
                    time.sleep(0.4)  # let the title settle
                    fresh = [w for w in self.desk.windows() if w.hwnd not in before] or fresh
                    new = fresh[0]
                    break
            if new is None:
                return (f"{started}, but no new window appeared on the agent desktop within {wait:.0f}s (it may have "
                        "reused an existing window, be still loading, or run in the background). Check list_windows."), None
            self.guard.checkpoint("input", "the app's window is open")  # don't pull the user back if they left meanwhile
            self.desk.focus(new)
            left = max(self.LOAD_MIN, min(self.LOAD_WAIT, deadline - time.monotonic()))
            if self._loaded(new, time.monotonic() + left):
                return f"{started}; new window {new.label()}", None
            return (f"{started}; new window {new.label()}. It is still loading: wait_for(condition='element', "
                    "query=...) for a control you need before using it."), None

        return self._action("input", body, max_wait=1.0)

    LOAD_WAIT = 6.0  # launch: how long it waits at most for a new window's controls once the window is there
    LOAD_MIN = 1.5  # ... even when the window took nearly all of `wait` to appear
    LOAD_STEADY = (1.5, 0.5)  # the window is ready once its controls stay the same this long (none / some)

    def _loaded(self, win: Win, until: float) -> bool:
        """Wait until a window that just opened has its controls; tell whether it got them in time.

        Ready once its controls stop changing for a moment. A window with none gets longer, since some apps build their
        page after the window shows, but a game never gets any. A Store app's window is a frame first, and the app
        moves into it a moment later as a CoreWindow: for one of those, look at the app part and wait for controls.
        """
        store = win.cls == "ApplicationFrameWindow"
        count, since = -1, 0.0
        while time.monotonic() < until:
            part = win.hwnd
            if store:
                part = win32.h(win32.FindWindowExW(win.hwnd, None, "Windows.UI.Core.CoreWindow", None))
            if not part:
                time.sleep(0.1)
                continue
            root = self.uia.try_snapshot(part, timeout=max(0.1, until - time.monotonic()))
            if root is None:
                return False  # not answering UI Automation yet
            now, t = len(Renderer(self.view(), None).actionable(root)), time.monotonic()
            if now != count:
                count, since = now, t
            elif t - since >= self.LOAD_STEADY[now > 0] and (now or not store):
                return True
            time.sleep(0.3)
        return False

    def clipboard_op(self, action: str = "get", text: str = "") -> Result:
        action = action.lower().strip()
        if action not in ("get", "set"):
            raise ToolFailure("action must be get or set")
        self.guard.wait_clear("input")
        if action == "get":
            value = self.clipboard.get()
            return Result(f"Clipboard text ({len(value)} chars):\n{value}" if value else "Clipboard has no text.")
        self.clipboard.set(text)
        return Result(f"Clipboard set ({len(text)} chars). Paste with press_keys('ctrl+v').")

    # ================================================================== waiting / live
    def watch(self, **kwargs) -> Result:
        """Look on live, call after call. Everything about it is in watch.py (loaded when it is needed: it uses numpy)."""
        if self._watcher is None:
            threads = os.environ.get("OPENBLAS_NUM_THREADS")
            os.environ["OPENBLAS_NUM_THREADS"] = "1"  # or numpy reserves 500 MB for threads that nobody needs
            try:
                from .watch import Watcher
            finally:  # not for the programs that the agent starts
                if threads is None:
                    del os.environ["OPENBLAS_NUM_THREADS"]
                else:
                    os.environ["OPENBLAS_NUM_THREADS"] = threads
            self._watcher = Watcher(self)
        return self._watcher.watch(**kwargs)

    def wait_for(self, condition: str = "screen_stable", query: str = "", timeout: float = 10.0) -> Result:
        cond = condition.lower().strip()
        timeout = max(0.0, min(600.0, timeout))
        t0 = time.monotonic()
        deadline = t0 + timeout
        q = query.lower().strip()

        def done(msg: str) -> Result:
            return Result(f"{msg} (after {time.monotonic() - t0:.1f}s)")

        def timed_out(msg: str) -> Result:
            return Result(f"Timed out after {timeout:.0f}s waiting for {msg}.")

        if cond in ("seconds", "time", "sleep"):
            end = t0 + timeout
            while time.monotonic() < end:
                time.sleep(min(0.25, end - time.monotonic()) if end > time.monotonic() else 0)
            return done(f"Waited {timeout:.1f}s")
        if cond == "desktop_active":
            ok = self.guard.wait_until(self.guard.on_screen_now, timeout)
            return done("The agent desktop is on screen") if ok else timed_out("the user to return to the agent desktop")
        if cond == "resumed":
            ok = self.guard.wait_until(lambda: not self.guard.user_paused, timeout)
            return done("The user resumed the agent") if ok else timed_out("the user to resume")
        if cond == "user_idle":
            ok = self.guard.wait_until(lambda: self.guard.user_active_age() is None and not self.guard.user_paused,
                                       timeout, poll=0.1)
            return done("The user is idle") if ok else timed_out("the user to stop using the mouse/keyboard")
        if cond in ("event", "any_event", "change"):
            seq = self.events.last_seq
            evs = self._late() or self.events.wait_new(seq, timeout)
            if not evs:
                return timed_out("any window event")
            self._told = (evs[-1]["seq"], time.monotonic())
            return done("Events:\n" + "\n".join(EventMonitor.render(evs, base=t0)))
        if cond in ("window_open", "window_closed"):
            if not q:
                raise ToolFailure("query = part of the window title is required")
            want_open = cond == "window_open"
            while True:
                wins = [w for w in self.desk.windows() if q in w.title.lower() or q in w.process.lower()]
                if want_open and wins:
                    return done(f"Window open: {wins[0].label()}")
                if not want_open and not wins:
                    return done(f"No window matching {query!r} remains")
                left = deadline - time.monotonic()
                if left <= 0:
                    return timed_out(f"a window {'matching' if want_open else 'to close:'} {query!r}")
                self.events.wait_new(self.events.last_seq, min(0.5, left))
        if cond in ("element", "element_gone"):
            if not q:
                raise ToolFailure("query = text of the element to wait for")
            while True:
                found = self._quick_find(q)
                if cond == "element" and found:
                    return done("Found: " + Renderer(self.view(), None).line(found, 0))
                if cond == "element_gone" and not found:
                    return done(f"No element matching {query!r} remains")
                if time.monotonic() >= deadline:
                    return timed_out(f"element {query!r} to {'appear' if cond == 'element' else 'disappear'}")
                time.sleep(0.4)
        if cond == "title":
            if not q:
                raise ToolFailure("query = text expected in the title of the window in front")
            while True:
                fg = self.desk.foreground()
                if fg and q in fg.title.lower():
                    self._remember()
                    return done(f"Window in front: {fg.label()}")
                left = deadline - time.monotonic()
                if left <= 0:
                    return timed_out(f"a window titled like {query!r} in front")
                self.events.wait_new(self.events.last_seq, min(0.5, left))
        if cond == "text":
            if not q:
                raise ToolFailure("query = text to look for on screen (OCR)")
            if not ocr.available():
                raise ToolFailure("Windows OCR is not available")
            while True:
                view = self.view()
                m = view.monitor
                img = self.grab_live(m.left, m.top, m.width, m.height)
                if img is not None:
                    for text, (lx, ly, lw, lh) in ocr.recognize(img):
                        if q in text.lower():
                            vx, vy = view.to_view(view.monitor.left + lx + lw / 2, view.monitor.top + ly + lh / 2)
                            return done(f"Text {text!r} visible at {vx},{vy}")
                if time.monotonic() >= deadline:
                    return timed_out(f"text {query!r} on screen")
                time.sleep(0.6)
        if cond in ("screen_stable", "screen_change", "idle"):
            away = Result("The agent desktop is not on screen; can't watch it. Use wait_for(condition='desktop_active').")
            m = self.view().monitor
            img = self.grab_live(m.left, m.top, m.width, m.height)
            if img is None:
                return away
            first = capture.thumb_signature(img)
            prev = first
            stable_since = time.monotonic()
            while True:
                time.sleep(0.15)
                img = self.grab_live(m.left, m.top, m.width, m.height)
                if img is None:
                    return away
                sig = capture.thumb_signature(img)
                now = time.monotonic()
                if cond == "screen_change":
                    diff = capture.signature_diff(first, sig)
                    if diff > 0.01:
                        return done(f"Screen changed ({diff:.0%} of the screen)")
                else:
                    if capture.signature_diff(prev, sig) > 0.002:
                        stable_since = now
                    elif now - stable_since >= 0.6:
                        return done("Screen is stable")
                prev = sig
                if now >= deadline:
                    return timed_out("the screen to " + ("change" if cond == "screen_change" else "settle"))
        raise ToolFailure("condition must be one of: screen_stable, screen_change, window_open, window_closed, element, "
                          "element_gone, text, title, event, seconds, user_idle, desktop_active, resumed")

    def _quick_find(self, q: str) -> Node | None:
        fg = self.desk.foreground()
        wins = self.desk.popups_over(fg) + ([fg] if fg else [])
        if not wins:
            wins = self.desk.windows()[:2]
        view = self.view()
        for _hwnd, root, _err in self.uia.snapshot_many([w.hwnd for w in wins], timeout=3.0):
            if root is None:
                continue
            hits = Renderer(view, None).matches(root, q, "", 1)
            if hits:
                return hits[0]
        return None

    def get_events(self, since: int = 0, wait: float = 0.0, max_events: int = 50) -> Result:
        max_events = max(1, min(500, max_events))
        if since <= 0:
            evs = self.events.since(0)[-max_events:]
            if not evs and wait > 0:
                evs = self.events.wait_new(self.events.last_seq, min(wait, 300))
        else:
            evs = self.events.since(since)
            if not evs and wait > 0:
                evs = self.events.wait_new(since, min(wait, 300))
        self._told = (self.events.last_seq, time.monotonic())
        lines = EventMonitor.render(evs, None, max_events) if evs else ["No new events."]
        lines.append(f"latest event id: {self.events.last_seq} (pass since={self.events.last_seq} next time to get only newer events)")
        lines.append(self.guard.status_line())
        return Result("\n".join(lines))

    def status(self) -> Result:
        g = self.guard
        ids = vdesktop.desktop_ids()
        fg = self._remember()
        hotkey = {
            "ok": "pauses every connected AI client",
            "shared": "held by another ycomputer-use process; it pauses this one too",
            "taken": "NOT available: another app uses that shortcut. Use the live viewer, or set --pause-hotkey",
        }.get(g.hotkey_state, g.hotkey_state)
        lines = [
            f"Ycomputer use {__version__} ({self.transport_note or self.cfg.transport})",
            f"Agent desktop: {g.agent_name} {('(' + str(g.agent_desktop) + ')') if g.agent_desktop else ''} - "
            + {"": "ON SCREEN, agent may act", "task_view": "hidden: Task View is open, input paused",
               "other_desktop": "not on screen: the user is on another desktop, input paused"}[g.hidden_by()],
            f"Virtual desktops: {len(ids) or 1}. Other desktops are private: never listed, captured or controlled.",
            f"Paused by user: {'yes (' + g.pause_source + ')' if g.user_paused else 'no'}; pause hotkey: "
            f"{self.cfg.pause_hotkey + ' (' + hotkey + ')' if self.cfg.pause_hotkey else 'disabled'}",
            f"User takeover: moving the mouse or typing pauses the agent for {self.cfg.takeover_seconds:.1f}s",
            f"Background UI Automation actions while user is away: {'on' if self.cfg.background_actions else 'off'}"
            + ("; READ-ONLY mode (all actions refused)" if self.cfg.read_only else ""),
            f"Monitors: {self._monitor_list()}; {self.view().describe()}",
            f"In front: {fg.label() if fg else '(none on agent desktop)'}",
            f"OCR: {'available' if ocr.available() else 'unavailable'}; overlay: {self.cfg.overlay}",
            f"Watching live (tool watch): {'on, monitor ' + str(g.watching[-1].index) if g.watching else 'off'}; sound levels: "
            + ("on" if self.cfg.sound else "switched off by the user"),
            f"Live viewer: {self.viewer_url or 'off'}",
            "Protected AI-client processes: " + (", ".join(sorted(set(self.client_pids.values()))) or "none"),
        ]
        if vdesktop.taskbar_lists_all():
            lines.append("Taskbar: " + TASKBAR_OFF_LIMITS)
        return Result("\n".join(lines))

    # ------------------------------------------------------------------ batch
    BATCH_SHOTS = 3  # screenshot steps per batch: every picture costs the model a lot to read

    def batch(self, steps: list[dict], stop_on_error: bool = True, screenshot: bool = False) -> Result:
        table = {
            "click": self.click, "type_text": self.type_text, "press_keys": self.press_keys, "scroll": self.scroll,
            "drag": self.drag, "move_mouse": self.move_mouse, "element_action": self.element_action,
            "window_action": self.window_action, "launch": self.launch, "wait_for": self.wait_for,
            "clipboard": self.clipboard_op, "screenshot": self.screenshot, "read_text": self.read_text,
        }
        if not steps:
            raise ToolFailure("steps is empty")
        if len(steps) > 50:
            raise ToolFailure("at most 50 steps per batch")
        out: list[str] = []
        images: list[tuple[bytes, str]] = []
        last_point = None
        try:  # check every step before running any, so a typo in step 5 doesn't leave steps 1-4 done
            plan = [self._batch_step(i, step, table) for i, step in enumerate(steps, 1)]
            if sum(tool == "screenshot" for tool, _, _ in plan) > self.BATCH_SHOTS:
                raise ToolFailure(f"at most {self.BATCH_SHOTS} screenshot steps per batch (each picture costs a lot "
                                  "to read); for one window, give the step window=, or read just its words with a "
                                  "read_text step")
        except ToolFailure as e:
            raise ToolFailure(f"{e}. Nothing was run.") from None

        for i, (tool, fn, args) in enumerate(plan, 1):
            self._followed = i < len(plan) or screenshot
            try:
                res = fn(**args)
                out.append(f"Step {i} {tool}: " + res.text.replace("\n", "\n  "))
                images += res.images
                last_point = res.point or last_point
            except TypeError as e:
                out.append(f"Step {i} {tool}: bad arguments ({e})")
                if stop_on_error:
                    break
            except (ToolFailure, Blocked, ValueError) as e:
                out.append(f"Step {i} {tool}: FAILED - {e}")
                if stop_on_error or isinstance(e, Blocked):
                    out.append(f"Stopped after step {i} of {len(steps)}.")
                    break
            finally:
                self._followed = False
        res = Result("\n".join(out), point=last_point)
        res.images = images + (self.screenshot().images if screenshot else [])
        return res

    def _batch_step(self, i: int, step, table: dict) -> tuple[str, object, dict]:
        """One batch step -> (tool, function, checked arguments).

        A step names its tool in "tool"; "action" is then the action of element_action, window_action or clipboard.
        Steps that name the tool in "action" (the older form) still work for every tool without an action of its own.
        """
        from .tools import BY_NAME, ArgError, coerce_args

        if not isinstance(step, dict):
            raise ToolFailure(f'step {i} must be an object like {{"tool": "click", "element": 12}}')
        step = {k: v for k, v in step.items() if v is not None}
        tool = str(step.pop("tool", "") or "").strip() or str(step.pop("action", "") or "").strip()
        if tool == "wait":
            tool, step = "wait_for", {"condition": "seconds", "timeout": step.get("seconds", step.get("timeout", 1))}
        fn = table.get(tool)
        if fn is None:
            owners = [t for t in SUB_ACTION_EXAMPLES if tool in _action_choices(BY_NAME[t])]
            hint = (f' ({tool!r} is an action of {" and ".join(owners)}; write the step as '
                    f'{{"tool": "{owners[0]}", "action": "{tool}", ...}})' if owners else "")
            raise ToolFailure(f"step {i}: unknown tool {tool!r}{hint}; tools: {', '.join(sorted(table))}, wait")
        spec = BY_NAME[tool]
        known = {p.name for p in spec.params} - {"screenshot"}
        args = {k: v for k, v in step.items() if k in known}
        # Without "tool", the step's "action" was the tool's name, so the tool's own action is missing.
        if tool in SUB_ACTION_EXAMPLES and "action" not in args and (tool != "clipboard" or "text" in args):
            raise ToolFailure(f'step {i}: {tool} needs its own "action" ({", ".join(_action_choices(spec))}). Name '
                              f'the tool in "tool" and its action in "action", e.g. {SUB_ACTION_EXAMPLES[tool]}')
        try:
            args = coerce_args(spec, args)
        except ArgError as e:
            raise ToolFailure(f"step {i} ({tool}): {e}") from None
        args.pop("screenshot", None)
        return tool, fn, args


# Tools that take an "action" of their own; in a batch step the tool itself is then named in "tool".
SUB_ACTION_EXAMPLES = {
    "element_action": '{"tool": "element_action", "action": "toggle", "element": 4}',
    "window_action": '{"tool": "window_action", "action": "maximize", "window": "#1234"}',
    "clipboard": '{"tool": "clipboard", "action": "set", "text": "hello"}',
}


def _action_choices(spec) -> list[str]:
    return next((list(p.enum or []) for p in spec.params if p.name == "action"), [])

