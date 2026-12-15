"""A small app for the tests that nobody notices: its windows are off the screen, have no taskbar button and never take
the focus. It prints the handle of its window. A "click" is the message WM_APP: wparam says how the app reacts, lparam
how many milliseconds that takes."""

import ctypes
import ctypes.wintypes as wt
import time

from ycomputer_use import win32

NOTHING, WORKS, ASIDE, BUILDS, BUSY, WORKS_ASIDE, CLOSES = range(7)
CLICK = 0x8000

WNDPROC = ctypes.WINFUNCTYPE(ctypes.c_ssize_t, wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM)
WS_POPUP, WS_CHILD, WS_VISIBLE, WS_EX_NOACTIVATE, WS_EX_TOOLWINDOW = 0x80000000, 0x40000000, 0x10000000, 0x08000000, 0x80


class WNDCLASS(ctypes.Structure):
    _fields_ = [("style", wt.UINT), ("proc", WNDPROC), ("cls_extra", ctypes.c_int), ("wnd_extra", ctypes.c_int),
                ("instance", wt.HINSTANCE), ("icon", wt.HICON), ("cursor", wt.HANDLE), ("background", wt.HBRUSH),
                ("menu", wt.LPCWSTR), ("name", wt.LPCWSTR)]


def run() -> None:
    u = ctypes.WinDLL("user32")
    u.DefWindowProcW.restype = ctypes.c_ssize_t
    u.DefWindowProcW.argtypes = [wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM]
    u.CreateWindowExW.restype = wt.HWND
    u.CreateWindowExW.argtypes = ([wt.DWORD, wt.LPCWSTR, wt.LPCWSTR, wt.DWORD] + [ctypes.c_int] * 4
                                  + [wt.HWND, wt.HMENU, wt.HINSTANCE, wt.LPVOID])
    u.SetTimer.argtypes = [wt.HWND, ctypes.c_size_t, wt.UINT, wt.LPVOID]
    u.KillTimer.argtypes = [wt.HWND, ctypes.c_size_t]
    u.DestroyWindow.argtypes = [wt.HWND]
    u.ShowWindow.argtypes = [wt.HWND, ctypes.c_int]
    app = {"main": None, "dialog": None, "until": 0.0}

    def window(title: str, ex: int, owner) -> int:
        return u.CreateWindowExW(WS_EX_NOACTIVATE | ex, "ycu-quiet", title, WS_POPUP, -9000, -9000, 200, 100, owner,
                                 None, None, None)

    def dialog(show: bool) -> None:
        app["dialog"] = window("Dialog", 0, app["main"])  # owned by the main window: no taskbar button
        if show:
            u.ShowWindow(app["dialog"], win32.SW_SHOWNOACTIVATE)

    def clicked(how: int, ms: int) -> None:
        if how in (WORKS, BUSY, WORKS_ASIDE):  # in the window's own thread: no message is answered meanwhile
            time.sleep(ms / 1000)
            if how == WORKS:
                dialog(True)
            elif how == WORKS_ASIDE:
                u.SetTimer(app["main"], ASIDE, 80, None)
        elif how == ASIDE:  # answers at once, and the dialog comes later
            u.SetTimer(app["main"], ASIDE, ms, None)
        elif how == BUILDS:  # the dialog is there at once, but shows when all its controls are in it
            dialog(False)
            app["until"] = time.monotonic() + ms / 1000
            u.SetTimer(app["main"], BUILDS, 50, None)
        elif how == CLOSES and app["dialog"]:
            u.DestroyWindow(app["dialog"])

    def timer(which: int) -> None:
        if which == BUILDS and time.monotonic() < app["until"]:
            u.CreateWindowExW(0, "STATIC", "", WS_CHILD | WS_VISIBLE, 0, 0, 9, 9, app["dialog"], None, None, None)
            return
        u.KillTimer(app["main"], which)
        if which == ASIDE:
            dialog(True)
        else:
            u.ShowWindow(app["dialog"], win32.SW_SHOWNOACTIVATE)

    def proc(hwnd, msg, wparam, lparam):
        if msg == CLICK:
            clicked(wparam, lparam)
        elif msg == win32.WM_TIMER:
            timer(wparam)
        elif msg == win32.WM_DESTROY and hwnd == app["main"]:
            u.PostQuitMessage(0)
        else:
            return u.DefWindowProcW(hwnd, msg, wparam, lparam)
        return 0

    cls = WNDCLASS(proc=WNDPROC(proc), name="ycu-quiet")
    u.RegisterClassW(ctypes.byref(cls))
    app["main"] = window("Quiet app", WS_EX_TOOLWINDOW, None)
    u.ShowWindow(app["main"], win32.SW_SHOWNOACTIVATE)
    print(app["main"], flush=True)
    msg = wt.MSG()
    while u.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
        u.TranslateMessage(ctypes.byref(msg))
        u.DispatchMessageW(ctypes.byref(msg))


if __name__ == "__main__":
    run()
