"""Top-level windows as the agent sees them: only those on the agent's virtual desktop."""

from __future__ import annotations

import ctypes
import json
import os
import re
import shutil
import subprocess
import threading
import time
import uuid
from dataclasses import dataclass

from . import vdesktop as vd
from . import win32
from .guard import Blocked, Guard

SHELL_CLASSES = {"Shell_TrayWnd", "Shell_SecondaryTrayWnd"}
SHELL_PROCESSES = {
    "explorer.exe", "startmenuexperiencehost.exe", "searchhost.exe", "shellexperiencehost.exe", "shellhost.exe",
    "textinputhost.exe", "searchapp.exe",
}
POPUP_CLASSES = {"#32768", "DropDown", "Xaml_WindowedPopupClass", "ComboLBox", "tooltips_class32"}
OWN_HWNDS: set[int] = set()  # overlay windows etc. created by this process


TASKBAR_OFF_LIMITS = (
    "Windows is set to show the windows of all desktops on the taskbar, and the other desktops belong to the user, so "
    "the agent leaves the taskbar alone. Use launch, list_windows and window_action instead. (The user can change this "
    "in Settings > System > Multitasking > Desktops.)"
)


class ToolFailure(Exception):
    """A user-facing error (bad window name, element gone...)."""


@dataclass
class Win:
    hwnd: int
    title: str
    cls: str
    pid: int
    process: str
    rect: tuple[int, int, int, int]
    minimized: bool
    maximized: bool
    desktop: uuid.UUID | None
    shell: bool
    owner: int
    topmost: bool

    def label(self) -> str:
        t = self.title or self.cls
        return f'"{t}" ({self.process}) #{self.hwnd}'


class Desk:
    """Window enumeration and management, filtered to the agent desktop."""

    def __init__(self, guard: Guard, mouse=None) -> None:
        self.guard = guard
        self.mouse = mouse
        self._desk_cache: dict[int, tuple[float, uuid.UUID | None]] = {}
        self._lock = threading.Lock()

    # ------------------------------------------------------------------ desktop membership
    def desktop_of(self, hwnd: int, max_age: float = 1.0) -> uuid.UUID | None:
        now = time.monotonic()
        with self._lock:
            hit = self._desk_cache.get(hwnd)
        if hit and now - hit[0] < max_age:
            return hit[1]
        d = vd.window_desktop(hwnd)
        with self._lock:
            if len(self._desk_cache) > 4000:
                self._desk_cache.clear()
            self._desk_cache[hwnd] = (now, d)
        return d

    def forget(self, hwnd: int) -> None:
        with self._lock:
            self._desk_cache.pop(hwnd, None)

    def membership(self, hwnd: int) -> str:
        """'agent', 'shared' (shell/pinned window visible on the agent desktop), or 'other'."""
        root = win32.h(win32.GetAncestor(hwnd, win32.GA_ROOT)) or hwnd
        if root in OWN_HWNDS:
            return "other"
        agent = self.guard.agent_desktop
        if agent is None:
            return "agent"
        d = self.desktop_of(root)
        if d is not None:
            return "agent" if d == agent else "other"
        # Unassigned (menus, tooltips, dialogs being created, shell UI, pinned windows): follow the owner chain.
        owner = win32.h(win32.GetAncestor(root, win32.GA_ROOTOWNER))
        if owner and owner != root:
            od = self.desktop_of(owner)
            if od == agent:
                return "agent"
            if od is not None:
                return "other"
        # Shell UI / pinned windows are only visible to the agent while its desktop is on screen.
        if win32.is_cloaked(root) or not self.guard.on_screen_now():
            return "other"
        if win32.class_name(root) in SHELL_CLASSES and vd.taskbar_lists_all():
            return "other"
        return "shared"

    def visible_to_agent(self, hwnd: int) -> bool:
        return self.membership(hwnd) in ("agent", "shared")

    # ------------------------------------------------------------------ enumeration
    def _info(self, hwnd: int, desktop: uuid.UUID | None) -> Win:
        pid = win32.window_pid(hwnd)
        st = win32.style(hwnd)
        ex = win32.ex_style(hwnd)
        cls = win32.class_name(hwnd)
        proc = win32.process_name(pid)
        return Win(
            hwnd=hwnd,
            title=win32.window_text(hwnd),
            cls=cls,
            pid=pid,
            process=proc,
            rect=win32.window_rect(hwnd),
            minimized=bool(win32.IsIconic(hwnd)),
            maximized=bool(st & win32.WS_MAXIMIZE),
            desktop=desktop,
            shell=cls in SHELL_CLASSES,
            owner=win32.h(win32.GetWindow(hwnd, win32.GW_OWNER)),
            topmost=bool(ex & win32.WS_EX_TOPMOST),
        )

    def windows(self, include_shell: bool = False, include_popups: bool = False) -> list[Win]:
        """Agent-desktop windows in z-order (topmost first)."""
        active = self.guard.on_screen_now()
        agent = self.guard.agent_desktop
        out: list[Win] = []
        for hwnd in win32.enum_windows():
            if hwnd in OWN_HWNDS or not win32.IsWindowVisible(hwnd):
                continue
            cls = win32.class_name(hwnd)
            if cls in SHELL_CLASSES:
                if include_shell and active:
                    out.append(self._info(hwnd, None))
                continue
            title = win32.window_text(hwnd)
            ex = win32.ex_style(hwnd)
            is_popup = cls in POPUP_CLASSES
            if is_popup and not include_popups:
                continue
            if not title and not is_popup:
                continue
            if ex & win32.WS_EX_TRANSPARENT and ex & win32.WS_EX_LAYERED:
                continue  # click-through overlay (game/Discord overlays, screen tools): nothing to interact with
            if ex & win32.WS_EX_TOOLWINDOW and ex & win32.WS_EX_NOACTIVATE and not is_popup:
                continue  # non-activatable tool window (notification hosts, floating badges)
            if cls in ("Progman", "WorkerW"):
                continue
            l, t, r, b = win32.window_rect(hwnd)
            if (r - l < 2 or b - t < 2) and not win32.IsIconic(hwnd):
                continue
            d = self.desktop_of(hwnd)
            if agent is None:
                if win32.is_cloaked(hwnd):
                    continue
            elif d is None:
                if not active or win32.is_cloaked(hwnd):
                    continue
                owner = win32.h(win32.GetWindow(hwnd, win32.GW_OWNER))
                if owner and self.desktop_of(owner) not in (None, agent):
                    continue
            elif d != agent:
                continue
            out.append(self._info(hwnd, d))
        return out

    def foreground(self) -> Win | None:
        fg = win32.h(win32.GetForegroundWindow())
        if not fg or fg in OWN_HWNDS:
            return None
        root = win32.h(win32.GetAncestor(fg, win32.GA_ROOT)) or fg
        if not self.visible_to_agent(root):
            return None
        return self._info(root, self.desktop_of(root))

    def popups_over(self, fg: Win | None) -> list[Win]:
        """Menus / dropdowns currently open above the foreground window (same process)."""
        if fg is None:
            return []
        out = []
        for hwnd in win32.enum_windows():
            if hwnd == fg.hwnd:
                break
            if hwnd in OWN_HWNDS or not win32.IsWindowVisible(hwnd) or win32.is_cloaked(hwnd):
                continue
            if win32.window_pid(hwnd) != fg.pid and win32.class_name(hwnd) != "#32768":
                continue
            l, t, r, b = win32.window_rect(hwnd)
            if r - l < 4 or b - t < 4:
                continue
            if not self.visible_to_agent(hwnd):
                continue
            out.append(self._info(hwnd, self.desktop_of(hwnd)))
        return out

    def taskbar(self) -> Win | None:
        if not self.guard.on_screen_now() or vd.taskbar_lists_all():
            return None
        for hwnd in win32.enum_windows():
            if win32.class_name(hwnd) == "Shell_TrayWnd":
                return self._info(hwnd, None)
        return None

    def resolve(self, spec: str) -> Win:
        """'' = foreground window; '#123' / '123' = handle; 'taskbar'; otherwise title or process substring."""
        spec = (spec or "").strip()
        if not spec:
            fg = self.foreground()
            if fg is None:
                if not self.guard.on_screen_now():
                    wins = self.windows()
                    if wins:
                        return wins[0]
                raise ToolFailure("No active window on the agent desktop. Use list_windows to pick one.")
            return fg
        if spec.lower() in ("taskbar", "start", "shell"):
            tb = self.taskbar()
            if tb is None:
                raise ToolFailure(TASKBAR_OFF_LIMITS if vd.taskbar_lists_all() else
                                  "The taskbar is only available while the agent desktop is on screen.")
            return tb
        m = re.fullmatch(r"#?(\d+)", spec)
        if m:
            hwnd = int(m.group(1))
            if not win32.IsWindow(hwnd) or not self.visible_to_agent(hwnd):
                raise ToolFailure(f"Window #{hwnd} does not exist on the agent desktop (it may have closed). "
                                  "Call list_windows.")
            return self._info(hwnd, self.desktop_of(hwnd))
        low = spec.lower()
        wins = self.windows(include_popups=False)
        exact = [w for w in wins if w.title.lower() == low]
        if exact:
            return exact[0]
        partial = [w for w in wins if low in w.title.lower()]
        if partial:
            return partial[0]
        procs = [w for w in wins if low == w.process.lower() or low + ".exe" == w.process.lower()
                 or low in w.process.lower()]
        if procs:
            return procs[0]
        names = ", ".join(w.label() for w in wins[:12]) or "none"
        raise ToolFailure(f"No window matching {spec!r} on the agent desktop. Open windows: {names}")

    # ------------------------------------------------------------------ geometry
    def window_at(self, sx: int, sy: int) -> int:
        hwnd = win32.h(win32.WindowFromPoint(win32.POINT(sx, sy)))
        root = win32.h(win32.GetAncestor(hwnd, win32.GA_ROOT)) if hwnd else 0
        return root or hwnd

    # ------------------------------------------------------------------ actions
    def in_front(self, hwnd: int) -> bool:
        """This window, or a dialog of its own, is the one in front."""
        fg = win32.h(win32.GetForegroundWindow())
        return not win32.IsIconic(hwnd) and hwnd in (fg, win32.h(win32.GetAncestor(fg, win32.GA_ROOTOWNER)))

    def focus(self, win: Win) -> bool:
        hwnd = win.hwnd
        if win32.IsIconic(hwnd):
            win32.ShowWindow(hwnd, win32.SW_RESTORE)
            time.sleep(0.15)
        if self.in_front(hwnd):
            return True
        win32.SetForegroundWindow(hwnd)
        time.sleep(0.05)
        if self.in_front(hwnd):
            return True
        if self.mouse is not None:
            self.mouse.nudge()  # input from this process lifts the foreground lock
        win32.SetForegroundWindow(hwnd)
        time.sleep(0.05)
        if self.in_front(hwnd):
            return True
        fg = win32.h(win32.GetForegroundWindow())
        me = win32.GetCurrentThreadId()
        fg_thread = win32.window_thread(fg) if fg else 0
        target_thread = win32.window_thread(hwnd)
        attached = []
        try:
            for t in {fg_thread, target_thread}:
                if t and t != me and win32.AttachThreadInput(me, t, True):
                    attached.append(t)
            win32.BringWindowToTop(hwnd)
            win32.SetForegroundWindow(hwnd)
        finally:
            for t in attached:
                win32.AttachThreadInput(me, t, False)
        time.sleep(0.08)
        return self.in_front(hwnd)

    def window_action(self, win: Win, action: str, rect_screen: tuple[int, int, int, int] | None = None) -> str:
        hwnd = win.hwnd
        a = action.lower()
        if a == "focus":
            if not self.focus(win):
                return f"Tried to focus {win.label()} but Windows kept another window in front."
            return f"Focused {win.label()}."
        if a == "minimize":
            win32.ShowWindow(hwnd, win32.SW_MINIMIZE)
        elif a == "maximize":
            win32.ShowWindow(hwnd, win32.SW_MAXIMIZE)
        elif a == "restore":
            win32.ShowWindow(hwnd, win32.SW_RESTORE)
        elif a == "close":
            win32.PostMessageW(hwnd, win32.WM_CLOSE, 0, 0)
        elif a in ("move", "resize", "move_resize"):
            if rect_screen is None:
                raise ToolFailure("move/resize need x, y (and width, height for resize)")
            if win32.IsZoomed(hwnd) or win32.IsIconic(hwnd):
                win32.ShowWindow(hwnd, win32.SW_RESTORE)
                time.sleep(0.1)
            # Compensate for the invisible resize borders so the *visible* frame lands where asked.
            rl, rt, rr, rb = win32.raw_window_rect(hwnd)
            fl, ft, fr, fb = win32.window_rect(hwnd)
            x, y, w, hgt = rect_screen
            if a == "move":
                w, hgt = fr - fl, fb - ft
            win32.SetWindowPos(
                hwnd, None, x - (fl - rl), y - (ft - rt), w + (fl - rl) + (rr - fr), hgt + (ft - rt) + (rb - fb),
                win32.SWP_NOZORDER | win32.SWP_NOACTIVATE,
            )
        else:
            raise ToolFailure("action must be focus, minimize, maximize, restore, close, move or resize")
        time.sleep(0.15)
        return f"{a} -> {win.label()}"

    # ------------------------------------------------------------------ launching
    _start_apps: list[dict] | None = None

    def start_apps(self) -> list[dict]:
        if Desk._start_apps is not None:
            return Desk._start_apps
        cache = os.path.join(os.environ.get("LOCALAPPDATA", os.path.expanduser("~")), "ycomputer-use", "startapps.json")
        try:
            if time.time() - os.path.getmtime(cache) < 86400:
                with open(cache, encoding="utf-8") as f:
                    Desk._start_apps = json.load(f)
                    return Desk._start_apps
        except OSError:
            pass
        apps: list[dict] = []
        try:
            out = subprocess.run(
                ["powershell", "-NoProfile", "-NonInteractive", "-Command",
                 "Get-StartApps | Select-Object Name,AppID | ConvertTo-Json -Compress"],
                capture_output=True, text=True, timeout=20, creationflags=0x08000000,
            ).stdout
            data = json.loads(out or "[]")
            apps = data if isinstance(data, list) else [data]
            os.makedirs(os.path.dirname(cache), exist_ok=True)
            with open(cache, "w", encoding="utf-8") as f:
                json.dump(apps, f)
        except Exception:
            apps = []
        Desk._start_apps = apps
        return apps

    def find_start_app(self, name: str) -> dict | None:
        low = name.lower().strip()
        apps = [a for a in self.start_apps() if a.get("Name") and a.get("AppID")]
        for test in (lambda n: n == low, lambda n: n.startswith(low), lambda n: low in n):
            hits = [a for a in apps if test(a["Name"].lower())]
            if hits:
                return min(hits, key=lambda a: len(a["Name"]))
        return None

    def launch(self, target: str, arguments: str = "") -> str:
        target = target.strip().strip('"')
        if not target:
            raise ToolFailure("target is empty")
        if re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*:", target) and not re.match(r"^[a-zA-Z]:\\", target):
            os.startfile(target)  # URL or protocol (https:, mailto:, ms-settings:...)
            return f"opened {target}"
        if os.path.exists(target) or shutil.which(target) or _app_path_registered(target):
            if arguments:
                os.startfile(target, arguments=arguments)
            else:
                os.startfile(target)
            return f"started {target}"
        app = self.find_start_app(target)
        if app:
            subprocess.Popen(["explorer.exe", "shell:AppsFolder\\" + app["AppID"]], creationflags=0x08000000)
            return f"started Start-menu app {app['Name']!r}"
        try:
            os.startfile(target)
            return f"started {target}"
        except OSError as e:
            raise ToolFailure(f"Couldn't find an app, file or URL called {target!r} ({e}).") from e


def _app_path_registered(name: str) -> bool:
    import winreg

    exe = name if name.lower().endswith(".exe") else name + ".exe"
    for root in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
        try:
            with winreg.OpenKey(root, r"Software\Microsoft\Windows\CurrentVersion\App Paths" + "\\" + exe):
                return True
        except OSError:
            continue
    return False


# --------------------------------------------------------------------------- clipboard


class Clipboard:
    def __init__(self) -> None:
        self._hwnd = 0

    def _owner(self) -> int:
        if not self._hwnd:
            HWND_MESSAGE = -3
            self._hwnd = win32.h(win32.CreateWindowExW(0, "STATIC", "ycu-clipboard", 0, 0, 0, 0, 0,
                                                       HWND_MESSAGE, None, None, None))
        return self._hwnd

    def _open(self) -> None:
        for _ in range(20):
            if win32.OpenClipboard(self._owner()):
                return
            time.sleep(0.05)
        raise ToolFailure("The clipboard is locked by another application; try again.")

    def get(self) -> str:
        self._open()
        try:
            if not win32.IsClipboardFormatAvailable(win32.CF_UNICODETEXT):
                return ""
            hmem = win32.GetClipboardData(win32.CF_UNICODETEXT)
            if not hmem:
                return ""
            ptr = win32.GlobalLock(hmem)
            try:
                return ctypes.wstring_at(ptr) if ptr else ""
            finally:
                win32.GlobalUnlock(hmem)
        finally:
            win32.CloseClipboard()

    def set(self, text: str) -> None:
        data = (text + "\0").encode("utf-16-le")
        self._open()
        try:
            win32.EmptyClipboard()
            hmem = win32.GlobalAlloc(win32.GMEM_MOVEABLE, len(data))
            ptr = win32.GlobalLock(hmem)
            ctypes.memmove(ptr, data, len(data))
            win32.GlobalUnlock(hmem)
            if not win32.SetClipboardData(win32.CF_UNICODETEXT, hmem):
                win32.GlobalFree(hmem)
                raise ToolFailure("Windows refused to set the clipboard.")
        finally:
            win32.CloseClipboard()


def ensure_not_blocked_window(win: Win) -> None:
    """Windows ignores injected input aimed at elevated (admin) windows; say so instead of failing silently."""
    if win.shell:
        return
    me_elevated = win32.is_process_elevated(win32.GetCurrentProcessId())
    target = win32.is_process_elevated(win.pid)
    if target and not me_elevated:
        raise Blocked(
            f"{win.label()} runs as administrator, and Windows blocks input from normal apps into admin windows (UIPI). "
            "Ask the user to do this step, or run the MCP server elevated.",
            "elevated",
        )
