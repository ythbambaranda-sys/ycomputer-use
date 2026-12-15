"""Live event feeds.

EventMonitor  - WinEvent hooks for window open/close/focus/title/menu/dialog
                changes plus virtual-desktop switches. Only events from the
                agent desktop are kept, so nothing about other desktops leaks.
InputMonitor  - low-level mouse/keyboard hooks that only record *when* the user
                physically touched an input device (never which key), so the
                agent can yield; plus the global pause hotkey.
"""

from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import logging
import threading
import time
from collections import deque
from collections.abc import Iterable

from . import vdesktop as vd
from . import win32
from .guard import Guard
from .inputs import parse_combo

log = logging.getLogger("ycomputer_use.events")

_RANGES = [
    (win32.EVENT_SYSTEM_FOREGROUND, win32.EVENT_SYSTEM_FOREGROUND),
    (win32.EVENT_SYSTEM_MENUPOPUPSTART, win32.EVENT_SYSTEM_MENUPOPUPEND),
    (win32.EVENT_SYSTEM_DIALOGSTART, win32.EVENT_SYSTEM_DIALOGEND),
    (win32.EVENT_SYSTEM_MINIMIZESTART, win32.EVENT_SYSTEM_MINIMIZEEND),
    (win32.EVENT_OBJECT_CREATE, win32.EVENT_OBJECT_HIDE),
    (win32.EVENT_OBJECT_NAMECHANGE, win32.EVENT_OBJECT_NAMECHANGE),
    (win32.EVENT_OBJECT_CLOAKED, win32.EVENT_OBJECT_UNCLOAKED),
]

KIND_TEXT = {
    "window_opened": "window opened",
    "window_closed": "window closed",
    "foreground": "now in front",
    "title_changed": "title changed",
    "menu_opened": "menu opened",
    "menu_closed": "menu closed",
    "dialog_opened": "dialog opened",
    "minimized": "minimized",
    "restored": "restored",
}


class EventMonitor(threading.Thread):
    def __init__(self, guard: Guard, desk, activity=None) -> None:
        super().__init__(daemon=True, name="ycu-events")
        self.guard = guard
        self.desk = desk
        self.activity = activity
        self.events: deque[dict] = deque(maxlen=3000)
        self.seq = 0
        self.cond = threading.Condition()
        self._apps: frozenset[int] = frozenset()  # wait_quiet: the apps whose windows count as a reaction ...
        self._stir = 0.0  # ... and when something last did
        self.tracked: dict[int, dict] = {}
        self._pending_titles: dict[int, tuple[float, str]] = {}
        self._front = 0  # the window this feed last reported in front
        self._was_active = guard.desktop_active()
        self._task_view = False
        self._stop = threading.Event()
        self.thread_id = 0
        self.ready = threading.Event()
        self._proc = win32.WINEVENTPROC(self._on_event)

    # ------------------------------------------------------------------ storage
    def _add(self, kind: str, hwnd: int = 0, title: str = "", process: str = "", text: str = "") -> None:
        with self.cond:
            self.seq += 1
            self.events.append({
                "seq": self.seq, "t": time.time(), "mono": time.monotonic(), "kind": kind, "hwnd": hwnd,
                "title": title, "process": process, "text": text,
            })
            self.cond.notify_all()

    @property
    def last_seq(self) -> int:
        return self.seq

    def since(self, seq: int) -> list[dict]:
        with self.cond:
            return [e for e in self.events if e["seq"] > seq]

    def wait_new(self, seq: int, timeout: float) -> list[dict]:
        deadline = time.monotonic() + max(0.0, timeout)
        with self.cond:
            while self.seq <= seq:
                left = deadline - time.monotonic()
                if left <= 0:
                    break
                self.cond.wait(left)
            return [e for e in self.events if e["seq"] > seq]

    def wait_quiet(self, quiet: float, max_wait: float, apps: Iterable[int] = ()) -> None:
        """Let the UI settle after an action: return once nothing new has happened for `quiet` seconds.

        New is any event of this feed, and any window, controls included, that one of the `apps` (process ids) makes,
        shows, hides or destroys: an app puts a dialog together control by control before the dialog shows.
        """
        with self.cond:
            self._apps, self._stir = frozenset(apps), time.monotonic()
            end, seq = self._stir + max_wait, self.seq
            while True:
                now = time.monotonic()
                if self.seq != seq:
                    self._stir, seq = now, self.seq
                left = min(self._stir + quiet, end) - now
                if left <= 0:
                    break
                self.cond.wait(left)
            self._apps = frozenset()

    # ------------------------------------------------------------------ hook callback (runs on this thread)
    def _on_event(self, _hook, event, hwnd, id_object, id_child, _thread, _time) -> None:
        try:
            hwnd = win32.h(hwnd)
            if not hwnd or hwnd in self.desk_own():
                return
            if event in (win32.EVENT_OBJECT_CLOAKED, win32.EVENT_OBJECT_UNCLOAKED):
                if id_object == win32.OBJID_WINDOW:
                    self.desk.forget(hwnd)
                return
            if event == win32.EVENT_SYSTEM_FOREGROUND:
                self._check_task_view()
                self._foreground(hwnd)
                return
            if event in (win32.EVENT_SYSTEM_MENUPOPUPSTART, win32.EVENT_SYSTEM_MENUPOPUPEND):
                if self.desk.visible_to_agent(hwnd):
                    self._add("menu_opened" if event == win32.EVENT_SYSTEM_MENUPOPUPSTART else "menu_closed", hwnd)
                return
            if event == win32.EVENT_SYSTEM_DIALOGSTART:
                if self.desk.visible_to_agent(hwnd):
                    self._add("dialog_opened", hwnd, win32.window_text(hwnd), win32.process_name(win32.window_pid(hwnd)))
                return
            if event in (win32.EVENT_SYSTEM_MINIMIZESTART, win32.EVENT_SYSTEM_MINIMIZEEND):
                if hwnd in self.tracked:
                    info = self.tracked[hwnd]
                    self._add("minimized" if event == win32.EVENT_SYSTEM_MINIMIZESTART else "restored", hwnd,
                              info["title"], info["process"])
                return
            if id_object != win32.OBJID_WINDOW or id_child != win32.CHILDID_SELF:
                return
            if self._apps and event != win32.EVENT_OBJECT_NAMECHANGE and win32.window_pid(hwnd) in self._apps:
                self._stir = time.monotonic()
            if event in (win32.EVENT_OBJECT_DESTROY, win32.EVENT_OBJECT_HIDE):
                info = self.tracked.pop(hwnd, None)
                self._pending_titles.pop(hwnd, None)
                if hwnd == self._front:
                    self._front = 0  # coming back is news again
                if info:
                    self._add("window_closed", hwnd, info["title"], info["process"])
                return
            if win32.h(win32.GetAncestor(hwnd, win32.GA_ROOT)) != hwnd:
                return
            if event == win32.EVENT_OBJECT_SHOW:
                self._maybe_track(hwnd, announce=True)
            elif event == win32.EVENT_OBJECT_NAMECHANGE and hwnd in self.tracked:
                title = win32.window_text(hwnd)
                if title != self.tracked[hwnd]["title"]:
                    self._pending_titles[hwnd] = (self._pending_titles.get(hwnd, (time.monotonic(), ""))[0], title)
        except Exception:  # never let an exception escape into the hook
            log.debug("event handler error", exc_info=True)

    def desk_own(self) -> set[int]:
        from .windows import OWN_HWNDS

        return OWN_HWNDS

    def _maybe_track(self, hwnd: int, announce: bool) -> None:
        if hwnd in self.tracked or not win32.IsWindowVisible(hwnd):
            return
        title = win32.window_text(hwnd)
        cls = win32.class_name(hwnd)
        if not title or cls in ("Progman", "WorkerW", "Shell_TrayWnd", "Shell_SecondaryTrayWnd"):
            return
        ex = win32.ex_style(hwnd)
        if ex & win32.WS_EX_TOOLWINDOW and not ex & win32.WS_EX_APPWINDOW and cls not in ("#32770",):
            if cls not in ("Windows.UI.Core.CoreWindow",):
                return
        if not self.desk.visible_to_agent(hwnd):
            return
        proc = win32.process_name(win32.window_pid(hwnd))
        self.tracked[hwnd] = {"title": title, "process": proc}
        if announce:
            self._add("window_opened", hwnd, title, proc)

    def _foreground(self, hwnd: int) -> None:
        root = win32.h(win32.GetAncestor(hwnd, win32.GA_ROOT)) or hwnd
        if not self.desk.visible_to_agent(root):
            return
        self._maybe_track(root, announce=True)
        if root == self._front:
            return  # Windows often reports one activation several times; once is enough
        self._front = root
        title = win32.window_text(root) or f"[{win32.class_name(root)}]"
        self._add("foreground", root, title, win32.process_name(win32.window_pid(root)))

    # ------------------------------------------------------------------ periodic work
    def _flush_titles(self) -> None:
        now = time.monotonic()
        for hwnd, (first, title) in list(self._pending_titles.items()):
            if now - first >= 0.4:
                self._pending_titles.pop(hwnd, None)
                info = self.tracked.get(hwnd)
                if info and title != info["title"]:
                    old = info["title"]
                    info["title"] = title
                    self._add("title_changed", hwnd, title, info["process"], text=f"was {old!r}")

    def _check_task_view(self) -> None:
        showing = vd.task_view_open()
        if showing == self._task_view:
            return
        self._task_view = showing
        if showing:
            self._add("desktop", text="Task View was opened; actions are paused until it is closed")
        else:
            self.guard.last_switch = time.monotonic()  # keeps its closing animation out of screenshots
            self._add("desktop", text="Task View was closed")

    def _check_desktop(self) -> None:
        self._check_task_view()
        self.guard.set_current_desktop(vd.current_desktop())
        # Compare with what this feed last reported: an action in progress may have noticed the switch before us.
        active = self.guard.desktop_active()
        if active != self._was_active:
            self._was_active = active
            if active:
                self._add("desktop", text=f"the user switched back to the agent desktop ({self.guard.agent_name}); "
                                          "actions are allowed again")
                self._resync()
            else:
                self._add("desktop", text="the user switched to another virtual desktop; mouse/keyboard actions are "
                                          "paused until they return")
            if self.activity:
                self.activity.note("Agent desktop " + ("on screen" if self.guard.desktop_active() else "hidden: user switched desktops"))

    def _resync(self) -> None:
        try:
            for w in self.desk.windows():
                if w.hwnd not in self.tracked:
                    self.tracked[w.hwnd] = {"title": w.title, "process": w.process}
        except Exception:
            log.debug("resync failed", exc_info=True)

    # ------------------------------------------------------------------ thread
    def run(self) -> None:
        vd.ensure_com()
        self.thread_id = win32.GetCurrentThreadId()
        hooks = []
        for lo, hi in _RANGES:
            hk = win32.SetWinEventHook(lo, hi, None, self._proc, 0, 0,
                                       win32.WINEVENT_OUTOFCONTEXT | win32.WINEVENT_SKIPOWNPROCESS)
            if hk:
                hooks.append(hk)
        self._resync()
        watcher = vd.RegistryWatcher()
        handles = (win32.HANDLE * 1)(watcher.event)
        msg = wt.MSG()
        self.ready.set()
        last_poll = 0.0
        try:
            while not self._stop.is_set():
                rc = win32.MsgWaitForMultipleObjects(1, handles, False, 150, win32.QS_ALLINPUT)
                if rc == win32.WAIT_OBJECT_0:
                    watcher.arm()
                    self._check_desktop()
                elif rc == win32.WAIT_OBJECT_0 + 1:
                    while win32.PeekMessageW(ctypes.byref(msg), None, 0, 0, win32.PM_REMOVE):
                        if msg.message == win32.WM_QUIT:
                            self._stop.set()
                            break
                        win32.TranslateMessage(ctypes.byref(msg))
                        win32.DispatchMessageW(ctypes.byref(msg))
                now = time.monotonic()
                if now - last_poll > 0.25:
                    last_poll = now
                    self._check_desktop()
                    self._flush_titles()
        finally:
            for hk in hooks:
                win32.UnhookWinEvent(hk)

    def stop(self) -> None:
        self._stop.set()
        if self.thread_id:
            win32.PostThreadMessageW(self.thread_id, win32.WM_QUIT, 0, 0)

    # ------------------------------------------------------------------ rendering
    @staticmethod
    def render(events: list[dict], base: float | None = None, limit: int = 60) -> list[str]:
        out = []
        evs = events[-limit:]
        if len(events) > limit:
            out.append(f"... {len(events) - limit} earlier events omitted")
        for e in evs:
            rel = f"{e['mono'] - base:+.1f}s" if base is not None else time.strftime("%H:%M:%S", time.localtime(e["t"]))
            k = e["kind"]
            if k in ("desktop", "user", "control"):
                body = e["text"]
            else:
                body = KIND_TEXT.get(k, k)
                if e["title"]:
                    body += f': "{e["title"]}"'
                if e["process"]:
                    body += f" ({e['process']})"
                if e["hwnd"] and k not in ("menu_opened", "menu_closed"):
                    body += f" #{e['hwnd']}"
                if e["text"]:
                    body += f" [{e['text']}]"
            out.append(f"#{e['seq']} {rel} {body}")
        return out


_MSG_HOOKS_ON = 0x8000 + 0x31  # WM_APP + n
_MSG_HOOKS_OFF = 0x8000 + 0x32


class InputMonitor(threading.Thread):
    """Detects physical (non-injected) input and the pause hotkey.

    Low-level hooks are only installed while the agent is acting, so that it can stop the instant the user grabs the
    mouse. When the agent is idle, the user's input is noticed by polling GetLastInputInfo every 100 ms instead: no
    hook in the input path, so games and everything else keep their full input latency.
    """

    def __init__(self, guard: Guard, hotkey: str) -> None:
        super().__init__(daemon=True, name="ycu-input")
        self.guard = guard
        self.hotkey = hotkey
        self.thread_id = 0
        self._mouse_proc = win32.HOOKPROC(self._on_mouse)
        self._kb_proc = win32.HOOKPROC(self._on_key)
        self._hm = None
        self._hk = None
        self._owner = None
        self.hooked = False
        self.hooks_ok = False
        self.injected_seen = 0  # our own events that passed through the hooks (proves they are live)

    def on_guard_event(self, what: str) -> None:
        """Guard listener: hook while acting, unhook when idle."""
        if not self.thread_id:
            return
        if what == "acting":
            win32.PostThreadMessageW(self.thread_id, _MSG_HOOKS_ON, 0, 0)
        elif what == "idle":
            win32.PostThreadMessageW(self.thread_id, _MSG_HOOKS_OFF, 0, 0)

    def _install(self) -> None:
        if self.hooked:
            return
        hmod = win32.GetModuleHandleW(None)
        self._hm = win32.SetWindowsHookExW(win32.WH_MOUSE_LL, self._mouse_proc, hmod, 0)
        self._hk = win32.SetWindowsHookExW(win32.WH_KEYBOARD_LL, self._kb_proc, hmod, 0)
        self.hooked = True
        self.hooks_ok = bool(self._hm and self._hk)

    def _uninstall(self) -> None:
        for h in (self._hm, self._hk):
            if h:
                win32.UnhookWindowsHookEx(h)
        self._hm = self._hk = None
        self.hooked = False

    def _on_mouse(self, code, wparam, lparam):
        if code >= 0:
            info = ctypes.cast(lparam, ctypes.POINTER(win32.MSLLHOOKSTRUCT)).contents
            if info.flags & (win32.LLMHF_INJECTED | win32.LLMHF_LOWER_IL_INJECTED):
                self.injected_seen += 1
            else:
                self.guard.note_physical_input("mouse")
        return win32.CallNextHookEx(None, code, wparam, lparam)

    def _on_key(self, code, wparam, lparam):
        if code >= 0:
            info = ctypes.cast(lparam, ctypes.POINTER(win32.KBDLLHOOKSTRUCT)).contents
            if info.flags & (win32.LLKHF_INJECTED | win32.LLKHF_LOWER_IL_INJECTED):
                self.injected_seen += 1
            else:
                self.guard.note_physical_input("keyboard")
        return win32.CallNextHookEx(None, code, wparam, lparam)

    def _register_hotkey(self) -> bool:
        if not self.hotkey:
            return False
        try:
            vks = parse_combo(self.hotkey)
        except ValueError:
            return False
        modmap = {0x11: win32.MOD_CONTROL, 0xA2: win32.MOD_CONTROL, 0xA3: win32.MOD_CONTROL, 0x12: win32.MOD_ALT,
                  0xA4: win32.MOD_ALT, 0xA5: win32.MOD_ALT, 0x10: win32.MOD_SHIFT, 0xA0: win32.MOD_SHIFT,
                  0xA1: win32.MOD_SHIFT, 0x5B: win32.MOD_WIN, 0x5C: win32.MOD_WIN}
        mods = 0
        for vk in vks[:-1]:
            mods |= modmap.get(vk, 0)
        return bool(win32.RegisterHotKey(None, 0x4C43, mods | win32.MOD_NOREPEAT, vks[-1]))

    def _poll_idle_input(self, last_seen: int) -> int:
        from . import inputs

        tick = win32.last_input_tick()
        if tick != last_seen and not self.hooked:
            # Ignore input events that came from our own SendInput calls. The difference is signed: our own event can
            # carry a slightly older tick than the one we noted right after sending it.
            since_ours = ctypes.c_int32((tick - inputs.LAST_INJECT_TICK) & 0xFFFFFFFF).value
            if since_ours > 300 or not inputs.LAST_INJECT_TICK:
                age = ((win32.GetTickCount() - tick) & 0xFFFFFFFF) / 1000.0
                self.guard.note_physical_input("mouse/keyboard", age=min(age, 60.0))
        return tick

    def _claim_hotkey(self) -> None:
        """Own the pause hotkey, or find out that another ycomputer-use process does (it pauses all of them)."""
        if not self.hotkey:
            self.guard.hotkey_state = "disabled"
            return
        name = "Local\\YcomputerUse.Hotkey." + self.hotkey.lower().replace(" ", "")
        if self._register_hotkey():
            self._owner = win32.CreateEventW(None, True, False, name)  # exists for as long as this process owns the key
            self.guard.hotkey_state = "ok"
            return
        SYNCHRONIZE = 0x00100000
        other = win32.OpenEventW(SYNCHRONIZE, False, name)
        if other:
            win32.CloseHandle(other)
        self.guard.hotkey_state = "shared" if other else "taken"

    def run(self) -> None:
        self.thread_id = win32.GetCurrentThreadId()
        self._claim_hotkey()
        last_claim = time.monotonic()
        msg = wt.MSG()
        last_seen = win32.last_input_tick()
        try:
            while True:
                # Wakes for hook callbacks / messages immediately, otherwise every 100 ms to poll for user input.
                win32.MsgWaitForMultipleObjects(0, None, False, 100, win32.QS_ALLINPUT)
                self.guard.sync_pause()
                if self.guard.hotkey_state in ("shared", "taken") and time.monotonic() - last_claim > 2:
                    last_claim = time.monotonic()
                    self._claim_hotkey()  # take over when the process that owned it has exited
                while win32.PeekMessageW(ctypes.byref(msg), None, 0, 0, win32.PM_REMOVE):
                    if msg.message == win32.WM_QUIT:
                        return
                    if msg.message == win32.WM_HOTKEY:
                        self.guard.toggle_pause("hotkey " + self.hotkey)
                    elif msg.message == _MSG_HOOKS_ON:
                        self._install()
                    elif msg.message == _MSG_HOOKS_OFF:
                        self._uninstall()
                    else:
                        win32.TranslateMessage(ctypes.byref(msg))
                        win32.DispatchMessageW(ctypes.byref(msg))
                last_seen = self._poll_idle_input(last_seen)
        finally:
            self._uninstall()
            win32.UnregisterHotKey(None, 0x4C43)

    def stop(self) -> None:
        if self.thread_id:
            win32.PostThreadMessageW(self.thread_id, win32.WM_QUIT, 0, 0)
