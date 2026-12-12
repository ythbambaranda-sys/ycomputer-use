"""Windows virtual-desktop awareness.

Uses only documented pieces so it keeps working across Windows builds:

* IVirtualDesktopManager (documented COM) answers "which desktop is this window on?".
* The Explorer registry key answers "which desktop is the user looking at?" and
  lists the desktops with their names.

The server binds itself to ONE desktop (the "agent desktop"). Windows on other
desktops are invisible to it, and real mouse/keyboard input is refused whenever
that desktop is not the one on screen, so a desktop the user opens later is
never touched.
"""

from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import threading
import uuid
import winreg
from collections.abc import Iterable

import comtypes
from comtypes import COMMETHOD, GUID, HRESULT, IUnknown

from . import win32

CLSID_VirtualDesktopManager = GUID("{AA509086-5CA9-4C25-8F95-589D3C07B48A}")


class IVirtualDesktopManager(IUnknown):
    _iid_ = GUID("{A5CD92FF-29BE-454C-8D04-D82879FB3F1B}")
    _methods_ = [
        COMMETHOD(
            [],
            HRESULT,
            "IsWindowOnCurrentVirtualDesktop",
            (["in"], wt.HWND, "topLevelWindow"),
            (["out"], ctypes.POINTER(wt.BOOL), "onCurrentDesktop"),
        ),
        COMMETHOD(
            [],
            HRESULT,
            "GetWindowDesktopId",
            (["in"], wt.HWND, "topLevelWindow"),
            (["out"], ctypes.POINTER(GUID), "desktopId"),
        ),
        COMMETHOD(
            [],
            HRESULT,
            "MoveWindowToDesktop",
            (["in"], wt.HWND, "topLevelWindow"),
            (["in"], ctypes.POINTER(GUID), "desktopId"),
        ),
    ]


_tls = threading.local()
_REG_PATH = r"Software\Microsoft\Windows\CurrentVersion\Explorer\VirtualDesktops"


def ensure_com() -> None:
    """Initialise COM (multi-threaded apartment) on the calling thread, once."""
    if not getattr(_tls, "com", False):
        try:
            comtypes.CoInitializeEx(comtypes.COINIT_MULTITHREADED)
        except OSError:
            pass  # already initialised in another mode; still usable
        _tls.com = True


def _manager() -> IVirtualDesktopManager | None:
    mgr = getattr(_tls, "vdm", None)
    if mgr is None and not getattr(_tls, "vdm_failed", False):
        ensure_com()
        try:
            mgr = comtypes.CoCreateInstance(
                CLSID_VirtualDesktopManager, interface=IVirtualDesktopManager, clsctx=comtypes.CLSCTX_ALL
            )
            _tls.vdm = mgr
        except Exception:
            _tls.vdm_failed = True
            mgr = None
    return mgr


def _to_uuid(g) -> uuid.UUID | None:
    try:
        u = uuid.UUID(str(g))
    except (ValueError, TypeError):
        return None
    return None if u.int == 0 else u


def window_desktop(hwnd: int) -> uuid.UUID | None:
    """Desktop the top-level window lives on, or None (shell windows, pinned/system windows)."""
    mgr = _manager()
    if mgr is None or not hwnd:
        return None
    try:
        return _to_uuid(mgr.GetWindowDesktopId(hwnd))
    except Exception:
        return None


def on_current_desktop(hwnd: int) -> bool | None:
    mgr = _manager()
    if mgr is None or not hwnd:
        return None
    try:
        return bool(mgr.IsWindowOnCurrentVirtualDesktop(hwnd))
    except Exception:
        return None


def move_own_window(hwnd: int, desktop: uuid.UUID) -> bool:
    """Move a window that belongs to THIS process to a desktop (documented API limit)."""
    mgr = _manager()
    if mgr is None:
        return False
    try:
        g = GUID("{" + str(desktop) + "}")
        mgr.MoveWindowToDesktop(hwnd, ctypes.byref(g))
        return True
    except Exception:
        return False


# --------------------------------------------------------------------------- places that show every desktop

SWITCHER_CLASSES = {"XamlExplorerHostIslandWindow", "MultitaskingViewFrame"}  # Windows 11, Windows 10
_ADVANCED = r"Software\Microsoft\Windows\CurrentVersion\Explorer\Advanced"


def _lists_all_desktops(setting: str) -> bool:
    """Settings > System > Multitasking > Desktops: are the windows of every desktop listed there? (Default: no.)"""
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, _ADVANCED) as key:
            return winreg.QueryValueEx(key, setting)[0] == 0
    except OSError:
        return False


def taskbar_lists_all() -> bool:
    return _lists_all_desktops("VirtualDesktopTaskbarFilter")


def alt_tab_lists_all() -> bool:
    return _lists_all_desktops("VirtualDesktopAltTabFilter")


def task_view_open() -> bool:
    """Is Task View (Win+Tab) showing? It previews every desktop and can switch, add and close them.

    The Alt+Tab switcher has the same window class but leaves the taskbar uncovered; it counts only if it lists the
    windows of all desktops. (Where it does cover the whole screen it counts too, for the moment it is up.)
    """
    fg = win32.h(win32.GetForegroundWindow())
    if not fg or win32.class_name(fg) not in SWITCHER_CLASSES:
        return False
    return win32.covers_monitor(fg) or alt_tab_lists_all()


# --------------------------------------------------------------------------- registry


def _session_key_path() -> str:
    sid = wt.DWORD(0)
    win32.ProcessIdToSessionId(win32.GetCurrentProcessId(), ctypes.byref(sid))
    return rf"Software\Microsoft\Windows\CurrentVersion\Explorer\SessionInfo\{sid.value}\VirtualDesktops"


def _read_binary(path: str, value: str) -> bytes | None:
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, path) as key:
            data, kind = winreg.QueryValueEx(key, value)
            if kind == winreg.REG_BINARY and isinstance(data, (bytes, bytearray)):
                return bytes(data)
    except OSError:
        return None
    return None


def current_desktop() -> uuid.UUID | None:
    """The virtual desktop currently shown on screen (None if unknown).

    Windows only keeps a record of it from the moment a second desktop is opened for the first time. On a PC that never
    had one, the windows on screen tell which desktop they are on.
    """
    for path in (_REG_PATH, _session_key_path()):
        data = _read_binary(path, "CurrentVirtualDesktop")
        if data and len(data) >= 16:
            return _to_uuid(uuid.UUID(bytes_le=data[:16]))
    for hwnd in win32.enum_windows():
        if win32.IsWindowVisible(hwnd) and not win32.is_cloaked(hwnd) and on_current_desktop(hwnd):
            desktop = window_desktop(hwnd)
            if desktop is not None:
                return desktop
    return None


def desktop_ids() -> list[uuid.UUID]:
    """All virtual desktops in Task View order."""
    for path in (_REG_PATH, _session_key_path()):
        data = _read_binary(path, "VirtualDesktopIDs")
        if data:
            return [uuid.UUID(bytes_le=data[i : i + 16]) for i in range(0, len(data) - 15, 16)]
    return []


def desktop_name(desktop: uuid.UUID | None) -> str:
    if desktop is None:
        return "unknown desktop"
    ids = desktop_ids()
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, _REG_PATH + r"\Desktops\{" + str(desktop).upper() + "}") as key:
            name, _ = winreg.QueryValueEx(key, "Name")
            if name:
                return str(name)
    except OSError:
        pass
    if desktop in ids:
        return f"Desktop {ids.index(desktop) + 1}"
    return "Desktop (closed)" if ids else "Desktop 1"


def _app_window(hwnd: int) -> bool:
    """A window of the kind the taskbar shows: visible, not a dialog of another window, not a tool window."""
    if not win32.IsWindowVisible(hwnd) or win32.h(win32.GetWindow(hwnd, win32.GW_OWNER)):
        return False
    ex = win32.ex_style(hwnd)
    return not ex & win32.WS_EX_TOOLWINDOW or bool(ex & win32.WS_EX_APPWINDOW)


def client_desktop(clients: Iterable[int]) -> uuid.UUID | None:
    """The desktop of the AI client's own window, where the user talks to the AI.

    clients = the processes above this server, nearest first (win32.client_process_ids()). The first of them that has an
    app window decides, by its topmost one: the AI app, or the terminal the AI runs in. That window keeps its desktop
    while the user looks at another one (it is only cloaked then), so a server that starts meanwhile still finds it.
    """
    order = list(clients)
    wanted = set(order)
    found: dict[int, list[int]] = {}
    for hwnd in win32.enum_windows():
        pid = win32.window_pid(hwnd)
        if pid in wanted and _app_window(hwnd):
            found.setdefault(pid, []).append(hwnd)
    known = desktop_ids()
    for pid in order:
        for hwnd in found.get(pid, ()):
            d = window_desktop(hwnd)
            if d is not None and (not known or d in known):  # not a window pinned to every desktop
                return d
    return None


def resolve_desktop(spec: str, clients: Iterable[int] = ()) -> uuid.UUID | None:
    """Turn a user spec ("auto", "current", "2", "Work", or a GUID) into a desktop id.

    auto (the default) = the desktop of the AI client's own window (client_desktop). An AI app may start, or restart, the
    server while the user is on another desktop, and that one must not become the agent's. Without such a window (a server
    started by a scheduled task, say) auto is the desktop on screen, like current.
    """
    spec = (spec or "auto").strip()
    if spec.lower() in ("", "auto"):
        return client_desktop(clients) or current_desktop()
    if spec.lower() in ("current", "here"):
        return current_desktop()
    ids = desktop_ids() or [d for d in (current_desktop(),) if d]
    if spec.isdigit():
        n = int(spec)
        return ids[n - 1] if 1 <= n <= len(ids) else None
    try:
        return uuid.UUID(spec.strip("{}"))
    except ValueError:
        pass
    for d in ids:
        if desktop_name(d).lower() == spec.lower():
            return d
    return None


class RegistryWatcher:
    """Signals a Win32 event whenever the VirtualDesktops key changes (desktop switch / add / remove)."""

    def __init__(self) -> None:
        self.event = win32.CreateEventW(None, False, False, None)
        self._key = None
        try:
            self._key = winreg.OpenKey(winreg.HKEY_CURRENT_USER, _REG_PATH, 0, winreg.KEY_NOTIFY | winreg.KEY_READ)
        except OSError:
            self._key = None
        self.arm()

    def arm(self) -> bool:
        if self._key is None:
            return False
        REG_NOTIFY_CHANGE_LAST_SET = 0x4
        rc = win32.RegNotifyChangeKeyValue(int(self._key), True, REG_NOTIFY_CHANGE_LAST_SET, self.event, True)
        return rc == 0
